"""Read-only XLSX and delimited-table coordinate evidence, without formula or scientific inference.

This is a selected-sheet cell view, not a spreadsheet renderer. The original
workbook or CSV/TSV file remains authoritative; drawings, charts and formula
results are never generated here. Callers can attach coordinate evidence to
document.notes.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import posixpath
import re
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from aletheia_nexus.core.logging_utils import is_reparse_point

NATIVE_TABLE_VERSION = "1"
NATIVE_TABLE_SCHEMA = "aletheia-nexus/native-source-grid/v1"
TABULAR_EVIDENCE_PREFIX = "Tabular SI coordinate evidence"
CELL_COLUMNS = [
    "column",
    "literal",
    "type",
    "formula",
    "cache_state",
    "number_format",
    "formula_attributes",
    "value_literal",
    "style_id",
]


class NativeTableLimitError(ValueError):
    """A complete source view exceeds an explicit resource budget."""

    def __init__(
        self,
        message: str,
        *,
        available_sheets=(),
        reason: str | None = None,
        observed: int | None = None,
        limit: int | None = None,
    ):
        super().__init__(message)
        self.available_sheets = list(available_sheets)
        self.reason = reason or next(
            (
                f"max_{kind}_exceeded"
                for kind in ("cells", "chars", "bytes")
                if f"max_{kind}" in message
            ),
            "table_limit_exceeded",
        )
        self.observed = observed
        self.limit = limit

    def notice_fields(self) -> dict[str, Any]:
        return dict(
            reason=self.reason,
            available_sheets=self.available_sheets,
            detail=str(self),
            observed=self.observed,
            limit=self.limit,
        )


def _column_letters(index: int) -> str:
    """Convert a 1-based column index into A1-style column letters."""
    if type(index) is not int or index < 1:
        raise ValueError("Column index must be a positive integer")
    letters: list[str] = []
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters.append(chr(65 + remainder))
    return "".join(reversed(letters))


# IDs with locale-dependent displays retain the original ID rather than guessing
# a display string. Custom format codes are read verbatim from styles.xml.
_BUILTIN_FORMATS = {
    0: "General",
    1: "0",
    2: "0.00",
    3: "#,##0",
    4: "#,##0.00",
    9: "0%",
    10: "0.00%",
    11: "0.00E+00",
    12: "# ?/?",
    13: "# ??/??",
    14: "mm-dd-yy",
    15: "d-mmm-yy",
    16: "d-mmm",
    17: "mmm-yy",
    18: "h:mm AM/PM",
    19: "h:mm:ss AM/PM",
    20: "h:mm",
    21: "h:mm:ss",
    22: "m/d/yy h:mm",
    37: "#,##0 ;(#,##0)",
    38: "#,##0 ;[Red](#,##0)",
    39: "#,##0.00;(#,##0.00)",
    40: "#,##0.00;[Red](#,##0.00)",
    45: "mm:ss",
    46: "[h]:mm:ss",
    47: "mmss.0",
    48: "##0.0E+0",
    49: "@",
}


def _children(node, name):
    return [n for n in node if n.tag.rsplit("}", 1)[-1] == name]


def _child(node, name):
    return next(iter(_children(node, name)), None)


def _part(base, target):
    path = posixpath.normpath(posixpath.join(posixpath.dirname(base), target))
    if target.startswith("/"):
        path = posixpath.normpath(target.lstrip("/"))
    if path.startswith("../") or path == "..":
        raise ValueError("XLSX relationship escapes the package")
    return path


def _relationships(archive, part, read_part):
    relpath = posixpath.join(
        posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels"
    )
    if relpath not in archive.namelist():
        return {}
    return {r.attrib["Id"]: r.attrib for r in ET.fromstring(read_part(relpath))}


def _string(node):
    """Display text excludes phonetic annotations; rich run properties survive."""
    runs = _children(node, "r")
    if not runs:
        text = _child(node, "t")
        return (text.text or "") if text is not None else "", []
    items = []
    for run in runs:
        text, props = _child(run, "t"), _child(run, "rPr")
        items.append(
            {
                "text": (text.text or "") if text is not None else "",
                "properties_xml": ET.tostring(props, encoding="unicode")
                if props is not None
                else None,
            }
        )
    return "".join(r["text"] for r in items), items


def _styles(read_part, part):
    if not part:
        return [{"numFmtId": 0, "formatCode": "General", "origin": "default"}]
    root = ET.fromstring(read_part(part))
    formats = _child(root, "numFmts")
    custom = (
        {int(n.attrib["numFmtId"]): n.attrib["formatCode"] for n in formats}
        if formats is not None
        else {}
    )
    xfs = _child(root, "cellXfs")
    if xfs is None:
        return [{"numFmtId": 0, "formatCode": "General", "origin": "default"}]
    out = []
    for xf in xfs:
        ident = int(xf.get("numFmtId", "0"))
        code = custom.get(ident, _BUILTIN_FORMATS.get(ident))
        out.append(
            {
                "numFmtId": ident,
                "formatCode": code,
                "origin": "custom" if ident in custom else "builtin",
                "xf_attributes": dict(xf.attrib),
            }
        )
    return out


def _assert_no_reparse_ancestors(path: Path) -> None:
    """Reject symlinks and Windows junctions/reparse points at leaf or any ancestor."""
    raw = Path(path)
    for part in (raw, *raw.parents):
        if is_reparse_point(part):
            raise ValueError(
                "Native table path must not be or traverse a symbolic link or reparse point"
            )
    abs_path = Path(os.path.abspath(raw))
    for part in (abs_path, *abs_path.parents):
        if is_reparse_point(part):
            raise ValueError(
                "Native table path must not be or traverse a symbolic link or reparse point"
            )


def read_native_xlsx(
    path: str | Path,
    *,
    sheets: list[str] | tuple[str, ...] | None = None,
    max_cells: int = 10_000,
    max_uncompressed_bytes: int = 64 * 1024 * 1024,
) -> dict:
    """Read every populated/formula cell of explicitly selected sheets, in order.

    Numbers, units and cached formula values remain source strings. Shared formula
    followers retain their declarations; formulas are not expanded or evaluated.
    Cell or archive budgets fail explicitly, never return a truncated table.
    Other worksheets are listed as unselected, not implicitly read in full.
    """
    if (
        type(max_cells) is not int
        or max_cells < 1
        or type(max_uncompressed_bytes) is not int
        or max_uncompressed_bytes < 1
    ):
        raise ValueError("XLSX resource limits must be positive integers")
    if sheets is not None and (
        isinstance(sheets, str) or not sheets or len(set(sheets)) != len(sheets)
    ):
        raise ValueError(
            "sheets must be a nonempty sequence of unique exact sheet names"
        )
    path = Path(path)
    _assert_no_reparse_ancestors(path)
    with path.open("rb") as source:
        source_hash = hashlib.file_digest(source, "sha256").hexdigest()
    warnings = {
        "charts_drawings_and_display_layout_not_rendered",
        "formula_caches_are_unverified_not_recalculated",
    }
    result = {
        "schema": NATIVE_TABLE_SCHEMA,
        "version": NATIVE_TABLE_VERSION,
        "source_workbook_sha256": source_hash,
        "source_filename": path.name,
        "cell_columns": CELL_COLUMNS.copy(),
        "representation": "Original column plus enclosing row identifies each cell. All selected populated/formula cells are retained with source literals, types, formula/cache and format metadata. No scientific headers, units or values are inferred. Styled empty cells are counted; row positions and merged ranges are retained. This is not a rendered workbook or proof of scientific correctness.",
        "sheets": [],
        "unselected_sheets": [],
    }
    with ZipFile(path) as archive:
        read_parts = set()
        uncompressed_bytes = 0
        known_sheet_names: list[str] = []

        def read_part(part):
            nonlocal uncompressed_bytes
            if part not in read_parts:
                uncompressed_bytes += archive.getinfo(part).file_size
                if uncompressed_bytes > max_uncompressed_bytes:
                    raise NativeTableLimitError(
                        "Selected XLSX parts exceed max_uncompressed_bytes; select fewer sheets or explicitly raise the limit; no view returned",
                        available_sheets=known_sheet_names,
                        reason="max_bytes_exceeded",
                        observed=uncompressed_bytes,
                        limit=max_uncompressed_bytes,
                    )
                read_parts.add(part)
            return archive.read(part)

        workbook_part = "xl/workbook.xml"
        if "_rels/.rels" in archive.namelist():
            for relation in ET.fromstring(read_part("_rels/.rels")):
                if relation.get("Type", "").endswith("/officeDocument"):
                    workbook_part = _part("", relation.attrib["Target"])
        workbook = ET.fromstring(read_part(workbook_part))
        relationships = _relationships(archive, workbook_part, read_part)
        shared_part = next(
            (
                _part(workbook_part, r["Target"])
                for r in relationships.values()
                if r.get("Type", "").endswith("/sharedStrings")
            ),
            None,
        )
        styles_part = next(
            (
                _part(workbook_part, r["Target"])
                for r in relationships.values()
                if r.get("Type", "").endswith("/styles")
            ),
            None,
        )
        shared = (
            [_string(n) for n in ET.fromstring(read_part(shared_part))]
            if shared_part
            else []
        )
        result["styles"] = styles = _styles(read_part, styles_part)
        sheet_list = _child(workbook, "sheets")
        if sheet_list is None:
            raise ValueError("XLSX workbook has no sheets")
        known_sheet_names = [s.attrib["name"] for s in sheet_list]
        known = set(known_sheet_names)
        if sheets is not None and not set(sheets) <= known:
            raise ValueError(
                "Unknown XLSX sheets: " + ", ".join(sorted(set(sheets) - known))
            )
        total = 0
        for source in sheet_list:
            name = source.attrib["name"]
            if sheets is not None and name not in sheets:
                result["unselected_sheets"].append(
                    {
                        "sheet": name,
                        "state": source.get("state", "visible"),
                        "reason": "not_selected_by_user_not_read",
                    }
                )
                continue
            rid = next(
                v for k, v in source.attrib.items() if k.rsplit("}", 1)[-1] == "id"
            )
            rel = relationships[rid]
            if rel.get("TargetMode") == "External" or not rel.get("Type", "").endswith(
                "/worksheet"
            ):
                raise ValueError(
                    f"Selected sheet {name!r} is external or not a worksheet; select supported worksheets explicitly"
                )
            part = _part(workbook_part, rel["Target"])
            sheet_raw = read_part(part)
            root = ET.fromstring(sheet_raw)
            dimension = _child(root, "dimension")
            merges = _child(root, "mergeCells")
            sheet = {
                "sheet": name,
                "state": source.get("state", "visible"),
                "source_part": part,
                "source_part_sha256": hashlib.sha256(sheet_raw).hexdigest(),
                "dimension": dimension.get("ref") if dimension is not None else None,
                "merged_ranges": [n.attrib["ref"] for n in merges]
                if merges is not None
                else [],
                "rows": [],
                "populated_cells": 0,
                "styled_empty_cells": 0,
                "rich_text": {},
            }
            data = _child(root, "sheetData")
            if data is not None:
                for row in data:
                    target = {
                        "row": int(row.attrib["r"]),
                        "span": row.get("spans"),
                        "cells": [],
                    }
                    for cell in _children(row, "c"):
                        coord = cell.attrib["r"]
                        match = re.fullmatch(r"([A-Z]+)([1-9][0-9]*)", coord)
                        if not match or int(match[2]) != target["row"]:
                            raise ValueError(
                                f"Invalid XLSX cell coordinate or row: {coord!r}"
                            )
                        value, formula, inline = (
                            _child(cell, "v"),
                            _child(cell, "f"),
                            _child(cell, "is"),
                        )
                        if value is None and formula is None and inline is None:
                            sheet["styled_empty_cells"] += 1
                            continue
                        total += 1
                        if total > max_cells:
                            raise NativeTableLimitError(
                                f"Selected XLSX sheets exceed max_cells={max_cells}; select fewer sheets; no partial view returned",
                                available_sheets=known_sheet_names,
                                reason="max_cells_exceeded",
                                observed=total,
                                limit=max_cells,
                            )
                        kind, literal, rich = (
                            cell.get("t", "n"),
                            value.text if value is not None else None,
                            [],
                        )
                        if kind == "s":
                            index = int(literal)
                            if not 0 <= index < len(shared):
                                raise ValueError(
                                    f"Unknown XLSX shared string {literal!r} at {coord}"
                                )
                            literal, rich = shared[index]
                        elif inline is not None:
                            literal, rich = _string(inline)
                        style = int(cell.get("s", "0"))
                        if not 0 <= style < len(styles):
                            raise ValueError(
                                f"Unknown XLSX cell style {style} at {coord}"
                            )
                        cache = (
                            "not_a_formula"
                            if formula is None
                            else "missing"
                            if value is None
                            else "empty"
                            if value.text is None
                            else "cached"
                        )
                        target["cells"].append(
                            [
                                match[1],
                                literal,
                                kind,
                                formula.text if formula is not None else None,
                                cache,
                                styles[style]["formatCode"],
                                dict(formula.attrib) if formula is not None else None,
                                value.text if value is not None else None,
                                style,
                            ]
                        )
                        sheet["populated_cells"] += 1
                        if rich:
                            sheet["rich_text"][coord] = rich
                        if isinstance(literal, str) and re.search(
                            r"_x[0-9A-Fa-f]{4}_", literal
                        ):
                            warnings.add(
                                "OOXML_string_escape_sequences_retained_not_decoded"
                            )
                    sheet["rows"].append(target)
            for tag in [
                "drawing",
                "legacyDrawing",
                "tableParts",
                "conditionalFormatting",
                "dataValidations",
                "extLst",
            ]:
                if _child(root, tag) is not None:
                    warnings.add(tag + "_metadata_not_interpreted")
            result["sheets"].append(sheet)
        if _child(workbook, "externalReferences") is not None:
            warnings.add("external_workbook_references_not_resolved")
        if _child(workbook, "definedNames") is not None:
            warnings.add("defined_names_not_interpreted")
        if any(s["formatCode"] is None for s in styles):
            warnings.add("unresolved_builtin_number_format_ID_preserved_not_guessed")
    result.update(
        populated_cells=total,
        complete_selected_sheet_cell_view=True,
        warnings=sorted(warnings),
        resource_usage={
            "uncompressed_bytes_read": uncompressed_bytes,
            "max_cells": max_cells,
            "max_uncompressed_bytes": max_uncompressed_bytes,
            "parts_read": sorted(read_parts),
        },
        table_notices=[],
    )
    return result


def native_table_notes(view: dict, *, max_chars: int = 200_000) -> str:
    """All scientific cells for document.notes; raw style XML stays in local view."""
    if type(max_chars) is not int or max_chars < 1:
        raise ValueError("max_chars must be a positive integer")

    def semantic_runs(runs):
        out = []
        for run in runs:
            item = {"text": run["text"]}
            if run["properties_xml"]:
                props = ET.fromstring(run["properties_xml"])
                for tag, key in [
                    ("vertAlign", "vertical_align"),
                    ("b", "bold"),
                    ("i", "italic"),
                ]:
                    node = _child(props, tag)
                    if node is not None:
                        item[key] = node.get("val", "true")
            out.append(item)
        return out

    sheets = []
    for sheet in view["sheets"]:
        declarations, unresolved = {}, {}
        for row in sheet["rows"]:
            for cell in row["cells"]:
                coord = cell[0] + str(row["row"])
                if cell[6]:
                    declarations[coord] = cell[6]
                if cell[5] is None:
                    unresolved[coord] = view["styles"][cell[8]]["numFmtId"]
        sheets.append(
            {
                **sheet,
                "rows": [
                    {**row, "cells": [cell[:6] for cell in row["cells"]]}
                    for row in sheet["rows"]
                ],
                "formula_declarations": declarations,
                "unresolved_number_format_ids": unresolved,
                "rich_text": {
                    coord: semantic_runs(runs)
                    for coord, runs in sheet["rich_text"].items()
                },
            }
        )
    projection = {
        **{key: value for key, value in view.items() if key != "styles"},
        "notes_presentation_version": "2",
        "cell_columns": CELL_COLUMNS[:6],
        "sheets": sheets,
    }
    text = (
        "Native XLSX coordinate evidence (derived; original workbook SHA identifies source):\n"
        + json.dumps(
            projection, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
    )
    if len(text) > max_chars:
        raise NativeTableLimitError(
            f"Complete XLSX notes exceed max_chars={max_chars}; select fewer sheets; no truncated notes returned",
            available_sheets=[
                s["sheet"] for s in [*view["sheets"], *view["unselected_sheets"]]
            ],
            reason="max_chars_exceeded",
            observed=len(text),
            limit=max_chars,
        )
    return text


def read_native_delimited(
    path: str | Path,
    *,
    delimiter: str | None = None,
    max_cells: int = 10_000,
    max_bytes: int = 16 * 1024 * 1024,
) -> dict:
    """Read a UTF-8 CSV/TSV file into an ``aletheia-nexus/native-source-grid/v1`` view.

    Cell literals remain exact raw strings, rows are 1-based, and columns use
    A1-style letters (``A``..``Z``, ``AA``...). Exceeding ``max_bytes`` or
    ``max_cells`` raises ``NativeTableLimitError`` without partial truncation.
    """
    if (
        type(max_cells) is not int
        or max_cells < 1
        or type(max_bytes) is not int
        or max_bytes < 1
    ):
        raise ValueError("Delimited table resource limits must be positive integers")
    path_obj = Path(path)
    _assert_no_reparse_ancestors(path_obj)
    if delimiter is None:
        suffix = path_obj.suffix.lower()
        if suffix == ".csv":
            resolved_delimiter = ","
        elif suffix == ".tsv":
            resolved_delimiter = "\t"
        else:
            raise ValueError(
                f"Unsupported delimited table suffix {path_obj.suffix!r}; expected .csv or .tsv"
            )
    else:
        if (
            not isinstance(delimiter, str)
            or len(delimiter) != 1
            or delimiter in {"\r", "\n", "\x00"}
        ):
            raise ValueError("delimiter must be a single character")
        resolved_delimiter = delimiter

    sheet_name = path_obj.stem or "Sheet1"
    st = path_obj.stat()
    if not path_obj.is_file():
        raise FileNotFoundError(path_obj)
    if st.st_size > max_bytes:
        raise NativeTableLimitError(
            f"Delimited table exceeds max_bytes={max_bytes}; no partial view returned",
            available_sheets=[sheet_name],
            reason="max_bytes_exceeded",
            observed=st.st_size,
            limit=max_bytes,
        )
    with path_obj.open("rb") as source:
        raw_bytes = source.read(max_bytes + 1)
    if len(raw_bytes) > max_bytes:
        raise NativeTableLimitError(
            f"Delimited table exceeds max_bytes={max_bytes}; no partial view returned",
            available_sheets=[sheet_name],
            reason="max_bytes_exceeded",
            observed=len(raw_bytes),
            limit=max_bytes,
        )
    source_hash = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8-sig", errors="strict")
    if "\x00" in text:
        raise ValueError("Delimited table contains NUL bytes")

    rows: list[dict] = []
    total_cells = 0
    max_cols = 0
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=resolved_delimiter)
        for row_num, raw_row in enumerate(reader, start=1):
            row_cells: list[list] = []
            max_cols = max(max_cols, len(raw_row))
            for col_idx, literal in enumerate(raw_row, start=1):
                total_cells += 1
                if total_cells > max_cells:
                    raise NativeTableLimitError(
                        f"Delimited table exceeds max_cells={max_cells}; no partial view returned",
                        available_sheets=[sheet_name],
                        reason="max_cells_exceeded",
                        observed=total_cells,
                        limit=max_cells,
                    )
                col_letter = _column_letters(col_idx)
                row_cells.append(
                    [
                        col_letter,
                        literal,
                        "str",
                        None,
                        "not_a_formula",
                        "@",
                        None,
                        literal,
                        0,
                    ]
                )
            rows.append(
                {
                    "row": row_num,
                    "span": f"1:{len(raw_row)}" if raw_row else None,
                    "cells": row_cells,
                }
            )
    except csv.Error as exc:
        raise ValueError(f"Invalid delimited table: {exc}") from exc

    dimension = (
        f"A1:{_column_letters(max_cols)}{len(rows)}" if rows and max_cols else None
    )
    return {
        "schema": NATIVE_TABLE_SCHEMA,
        "version": NATIVE_TABLE_VERSION,
        "source_workbook_sha256": source_hash,
        "source_filename": path_obj.name,
        "source_format": "tsv" if resolved_delimiter == "\t" else "csv",
        "delimiter": resolved_delimiter,
        "cell_columns": CELL_COLUMNS.copy(),
        "representation": (
            "Original column plus enclosing row identifies each cell. All delimited "
            "cells are retained as raw source string literals without type, unit, or "
            "scientific inference. This is not proof of scientific correctness."
        ),
        "styles": [{"numFmtId": 0, "formatCode": "@", "origin": "default"}],
        "sheets": [
            {
                "sheet": sheet_name,
                "state": "visible",
                "source_part": path_obj.name,
                "source_part_sha256": source_hash,
                "dimension": dimension,
                "merged_ranges": [],
                "rows": rows,
                "populated_cells": total_cells,
                "styled_empty_cells": 0,
                "rich_text": {},
            }
        ],
        "unselected_sheets": [],
        "populated_cells": total_cells,
        "complete_selected_sheet_cell_view": True,
        "warnings": [],
        "resource_usage": {
            "bytes_read": len(raw_bytes),
            "max_bytes": max_bytes,
            "max_cells": max_cells,
        },
        "table_notices": [],
    }


def format_native_table_evidence(
    view: dict,
    *,
    filename: str | None = None,
    max_chars: int = 200_000,
) -> str:
    """Format deterministic sheet!cell coordinate evidence for document.notes."""
    if type(max_chars) is not int or max_chars < 1:
        raise ValueError("max_chars must be a positive integer")
    name = filename or view.get("source_filename") or "table"
    sha = str(view.get("source_workbook_sha256") or "")
    lines = [f"{TABULAR_EVIDENCE_PREFIX} ({name}, sha256={sha}):"]
    for sheet in view.get("sheets", []):
        sheet_name = sheet["sheet"]
        lines.append(f"Sheet: {sheet_name}")
        for row in sheet.get("rows", []):
            row_num = row["row"]
            parts: list[str] = []
            for cell in row.get("cells", []):
                col, literal, _, formula, cache_state = (
                    cell[0],
                    cell[1],
                    cell[2],
                    cell[3],
                    cell[4],
                )
                formula_attrs = cell[6] if len(cell) > 6 else None
                coord = f"{sheet_name}!{col}{row_num}"
                if literal is None:
                    if formula is not None or formula_attrs:
                        formula_label = formula if formula is not None else "shared"
                        parts.append(
                            f"{coord}=[formula={formula_label}; cache={cache_state}]"
                        )
                elif literal == "" and formula is None and not formula_attrs:
                    continue
                else:
                    safe_val = (
                        json.dumps(literal, ensure_ascii=False)
                        if ("\n" in literal or "\r" in literal or "\t" in literal)
                        else literal
                    )
                    if formula is not None:
                        parts.append(f"{coord}={safe_val} [formula={formula}]")
                    elif formula_attrs:
                        parts.append(f"{coord}={safe_val} [formula=shared]")
                    else:
                        parts.append(f"{coord}={safe_val}")
            if parts:
                lines.append(" | ".join(parts))
    text = "\n".join(lines)
    if len(text) > max_chars:
        raise NativeTableLimitError(
            f"Tabular coordinate evidence exceeds max_chars={max_chars}; select fewer sheets; no truncated notes returned",
            available_sheets=[
                s["sheet"]
                for s in [*view.get("sheets", []), *view.get("unselected_sheets", [])]
            ],
            reason="max_chars_exceeded",
            observed=len(text),
            limit=max_chars,
        )
    return text


def make_table_notice(
    *,
    filename: str,
    reason: str,
    available_sheets: list[str] | tuple[str, ...] = (),
    detail: str = "",
    paper_id: str | None = None,
    source_id: str | None = None,
    attachment_id: str | None = None,
    attachment_sha256: str | None = None,
    max_cells: int | None = None,
    max_bytes: int | None = None,
    observed: int | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Build a canonical limit/truncation notice for oversized or partial tables."""
    notice: dict[str, Any] = {
        "filename": filename,
        "reason": reason,
        "available_sheets": list(available_sheets),
        "detail": detail,
    }
    if paper_id is not None:
        notice["paper_id"] = paper_id
    if source_id is not None:
        notice["source_id"] = source_id
    if attachment_id is not None:
        notice["attachment_id"] = attachment_id
    if attachment_sha256 is not None:
        notice["attachment_sha256"] = attachment_sha256
    if max_cells is not None:
        notice["max_cells"] = max_cells
    if max_bytes is not None:
        notice["max_bytes"] = max_bytes
    if observed is not None and limit is not None:
        notice.update(observed=observed, limit=limit)
    return notice


def build_tabular_cell_index(view: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Build a coordinate-keyed index preserving exact literals, formulas, and cache state."""
    index: dict[str, dict[str, Any]] = {}
    for sheet in view.get("sheets", []):
        sheet_name = str(sheet.get("sheet") or "")
        for row in sheet.get("rows", []):
            row_num = int(row["row"])
            for cell in row.get("cells", []):
                if isinstance(cell, dict):
                    col = str(cell.get("column") or "")
                    coord = str(cell.get("cell") or f"{col}{row_num}")
                    literal = cell.get("literal")
                    if literal is None and "literal_value" in cell:
                        literal = cell.get("literal_value")
                    kind = cell.get("value_kind") or cell.get("type")
                    formula = cell.get("formula")
                    cache_state = cell.get("cache_state")
                    number_format = cell.get("number_format")
                    formula_attrs = cell.get("formula_attributes")
                    unit = cell.get("unit")
                else:
                    col = str(cell[0])
                    coord = f"{col}{row_num}"
                    literal = cell[1]
                    kind = cell[2] if len(cell) > 2 else None
                    formula = cell[3] if len(cell) > 3 else None
                    cache_state = cell[4] if len(cell) > 4 else "not_a_formula"
                    number_format = cell[5] if len(cell) > 5 else None
                    formula_attrs = cell[6] if len(cell) > 6 else None
                    unit = None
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
                cached_value = (
                    literal
                    if is_formula and cache_state == "cached" and literal is not None
                    else None
                )
                is_blank = (not is_formula) and (literal is None or literal == "")
                cell_ref = f"{sheet_name}!{coord}"
                index[cell_ref] = {
                    "sheet": sheet_name,
                    "cell": coord,
                    "cell_ref": cell_ref,
                    "row": row_num,
                    "column": col,
                    "literal": literal,
                    "literal_value": literal,
                    "value_kind": "blank" if is_blank and kind is None else kind,
                    "formula": resolved_formula,
                    "formula_attributes": formula_attrs,
                    "cached_value": cached_value,
                    "cache_state": cache_state or "not_a_formula",
                    "number_format": number_format,
                    "unit": unit,
                    "is_blank": is_blank,
                }
    return index


def summarize_tabular_sheets(view: dict[str, Any]) -> list[dict[str, Any]]:
    """Return compact per-sheet metadata from a native-source-grid/v1 view."""
    summaries: list[dict[str, Any]] = []
    for sheet in view.get("sheets", []):
        summaries.append(
            {
                "sheet": str(sheet.get("sheet") or ""),
                "state": str(sheet.get("state") or "visible"),
                "source_part": sheet.get("source_part"),
                "source_part_sha256": sheet.get("source_part_sha256"),
                "dimension": sheet.get("dimension"),
                "populated_cells": int(sheet.get("populated_cells") or 0),
                "styled_empty_cells": int(sheet.get("styled_empty_cells") or 0),
                "merged_ranges": list(sheet.get("merged_ranges") or []),
            }
        )
    return summaries


_NOTE_FORMULA_ONLY_RE = re.compile(
    r"^\[formula=(?P<formula>.*?); cache=(?P<cache>[^\]]+)\]$"
)
_NOTE_FORMULA_VAL_RE = re.compile(r"^(?P<val>.*?) \[formula=(?P<formula>.*)\]$")


def parse_tabular_evidence_note(note: str) -> dict[str, Any] | None:
    """Parse ``format_native_table_evidence`` text back into attachment & cell metadata."""
    if not isinstance(note, str) or not note.startswith(TABULAR_EVIDENCE_PREFIX):
        return None
    lines = note.splitlines()
    if not lines:
        return None
    header = lines[0]
    prefix_paren = TABULAR_EVIDENCE_PREFIX + " ("
    if not header.startswith(prefix_paren) or not header.endswith("):"):
        return None
    inner = header[len(prefix_paren) : -2]
    if ", sha256=" not in inner:
        return None
    filename, sha256 = inner.rsplit(", sha256=", 1)
    filename = filename.strip()
    sha256 = sha256.strip().casefold()

    sheets: list[str] = []
    cell_index: dict[str, dict[str, Any]] = {}
    current_sheet: str | None = None
    for raw_line in lines[1:]:
        if raw_line.startswith("Sheet: "):
            current_sheet = raw_line[len("Sheet: ") :]
            if current_sheet not in sheets:
                sheets.append(current_sheet)
            continue
        if not current_sheet or not raw_line:
            continue
        sep = re.compile(
            rf"(?:^| \| ){re.escape(current_sheet)}!(?P<cell>(?P<col>[A-Z]+)(?P<row>[1-9][0-9]*))="
        )
        matches = list(sep.finditer(raw_line))
        for idx, m in enumerate(matches):
            val_start = m.end()
            val_end = (
                matches[idx + 1].start() if idx + 1 < len(matches) else len(raw_line)
            )
            rhs = raw_line[val_start:val_end]
            coord = m.group("cell")
            col = m.group("col")
            row_num = int(m.group("row"))
            cell_ref = f"{current_sheet}!{coord}"

            literal: str | None
            formula: str | None = None
            cache_state = "not_a_formula"
            cached_value: str | None = None

            only_m = _NOTE_FORMULA_ONLY_RE.fullmatch(rhs)
            if only_m is not None:
                literal = None
                formula = only_m.group("formula")
                cache_state = only_m.group("cache")
            else:
                val_m = _NOTE_FORMULA_VAL_RE.fullmatch(rhs)
                if val_m is not None:
                    raw_val = val_m.group("val")
                    formula = val_m.group("formula")
                    cache_state = "cached"
                else:
                    raw_val = rhs
                if raw_val.startswith('"') and raw_val.endswith('"'):
                    try:
                        decoded = json.loads(raw_val)
                        if isinstance(decoded, str) and any(
                            ch in decoded for ch in ("\n", "\r", "\t")
                        ):
                            raw_val = decoded
                    except (ValueError, TypeError):
                        pass
                literal = raw_val
                if cache_state == "cached":
                    cached_value = literal

            cell_index[cell_ref] = {
                "sheet": current_sheet,
                "cell": coord,
                "cell_ref": cell_ref,
                "row": row_num,
                "column": col,
                "literal": literal,
                "literal_value": literal,
                "value_kind": None,
                "formula": formula,
                "formula_attributes": None,
                "cached_value": cached_value,
                "cache_state": cache_state,
                "number_format": None,
                "unit": None,
                "is_blank": False,
            }
    return {
        "attachment_filename": filename,
        "attachment_sha256": sha256,
        "sheets": [{"sheet": s, "state": "visible"} for s in sheets],
        "cell_index": cell_index,
        "populated_cells": len(cell_index),
    }
