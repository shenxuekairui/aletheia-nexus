"""Resolvable references are necessary evidence, never proof of scientific support."""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import re
from copy import deepcopy
from pathlib import Path
from string import ascii_letters, ascii_lowercase

from aletheia_nexus.content.export import write_ai_export
from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.core.logging_utils import is_reparse_point

from .contracts import digest, export_formats, response_schema, validate
from .materials import tabular_cells_discrepancies
from .native_table import (
    NativeTableLimitError,
    build_tabular_cell_index,
    parse_tabular_evidence_note,
    read_native_delimited,
    read_native_xlsx,
    summarize_tabular_sheets,
)
from .provider import ProcessingError

RESULT_SCHEMA = "aletheia-nexus/extraction-result/v1"
FIELD_STATUS = {
    "reported": "原文报告",
    "normalized": "规范化",
    "not_reported": "材料中未报告",
    "ambiguous": "有歧义",
    "unconfirmed": "未确认",
}
NATURE_LABELS = {
    None: "未指定",
    "reported": "直接报告",
    "author_interpretation": "作者解释",
    "ai_synthesis": "AI 归纳",
}


_TABULAR_FORMULA_ONLY_RE = re.compile(
    r"^\[formula=(?P<formula>.*?); cache=(?P<cache>[^\]]+)\]$"
)
_TABULAR_FORMULA_VAL_RE = re.compile(r"^(?P<val>.*?) \[formula=(?P<formula>.*)\]$")


def _document_tabular_sources(document: dict) -> list[dict]:
    """Return normalized tabular source descriptors for one package document."""
    sources: list[dict] = []
    seen_keys: set[tuple[str, str]] = set()
    doc_id = str(document.get("id") or "")
    fallback_paper_id = (
        document.get("_paper_id")
        or (document.get("source") or {}).get("paper_id")
        or doc_id
    )
    for raw_ts in document.get("tabular_sources") or []:
        att_sha = str(
            raw_ts.get("attachment_sha256") or raw_ts.get("sha256") or ""
        ).casefold()
        att_filename = str(
            raw_ts.get("attachment_filename") or raw_ts.get("filename") or ""
        )
        att_id = str(
            raw_ts.get("attachment_id")
            or raw_ts.get("id")
            or ("si_" + att_sha[:16] if att_sha else "si_unknown")
        )
        if isinstance(raw_ts.get("cell_index"), dict):
            cell_index = raw_ts["cell_index"]
        elif raw_ts.get("cells"):
            cell_index = {
                str(c.get("cell_ref") or f"{c['sheet']}!{c['cell']}"): c
                for c in raw_ts["cells"]
            }
        elif raw_ts.get("sheets") and any(
            "rows" in s or "cells" in s for s in raw_ts["sheets"]
        ):
            if any("rows" in s for s in raw_ts["sheets"]):
                cell_index = build_tabular_cell_index({"sheets": raw_ts["sheets"]})
            else:
                cell_index = {}
                for sheet in raw_ts["sheets"]:
                    sname = str(sheet.get("sheet") or "")
                    for cell in sheet.get("cells", []):
                        cref = str(cell.get("cell_ref") or f"{sname}!{cell['cell']}")
                        cell_index[cref] = {"sheet": sname, **cell, "cell_ref": cref}
        else:
            cell_index = {}
        normalized = {
            **raw_ts,
            "paper_id": raw_ts.get("paper_id") or fallback_paper_id,
            "source_id": raw_ts.get("source_id") or doc_id,
            "attachment_id": att_id,
            "attachment_filename": att_filename,
            "attachment_sha256": att_sha,
            "receipt_sha256": (
                str(raw_ts["receipt_sha256"]).casefold()
                if raw_ts.get("receipt_sha256")
                else None
            ),
            "sheets": list(raw_ts.get("sheets") or []),
            "unselected_sheets": list(raw_ts.get("unselected_sheets") or []),
            "table_notices": list(raw_ts.get("table_notices") or []),
            "cell_index": cell_index,
        }
        sources.append(normalized)
        seen_keys.add((att_sha, att_filename))
    for idx, note in enumerate(document.get("notes") or []):
        parsed = parse_tabular_evidence_note(note)
        if parsed is None:
            continue
        sha = parsed["attachment_sha256"]
        fname = parsed["attachment_filename"]
        if any(
            (sha and k_sha == sha) or (fname and k_name == fname)
            for k_sha, k_name in seen_keys
        ):
            continue
        sources.append(
            {
                "paper_id": fallback_paper_id,
                "source_id": doc_id,
                "attachment_id": "si_" + sha[:16] if sha else f"si_note_{idx + 1}",
                "attachment_filename": fname,
                "attachment_sha256": sha,
                "receipt_sha256": None,
                "path": None,
                "receipt_path": None,
                "sheets": parsed["sheets"],
                "unselected_sheets": [],
                "table_notices": [],
                "cell_index": parsed["cell_index"],
            }
        )
        seen_keys.add((sha, fname))
    return sources


def _known_tabular_sheet_names(document: dict, tab_sources: list[dict]) -> list[str]:
    names: set[str] = set()
    for ts in tab_sources:
        for s in ts.get("sheets", []):
            if s.get("sheet"):
                names.add(str(s["sheet"]))
        for s in ts.get("unselected_sheets", []):
            if s.get("sheet"):
                names.add(str(s["sheet"]))
        for cell in ts.get("cell_index", {}).values():
            if cell.get("sheet"):
                names.add(str(cell["sheet"]))
    for notice in document.get("table_notices") or []:
        for s in notice.get("available_sheets") or []:
            if s:
                names.add(str(s))
    return sorted(names, key=len, reverse=True)


def _split_tabular_rhs(
    raw_rhs: str,
) -> tuple[str | None, str | None, str | None]:
    """Extract (quoted_literal, quoted_formula, quoted_cache) from quote RHS."""
    rhs = raw_rhs
    next_cell_m = re.search(r" \| [^\s!|]+![A-Z]+[1-9][0-9]*=", rhs)
    if next_cell_m is not None:
        rhs = rhs[: next_cell_m.start()]
    only_m = _TABULAR_FORMULA_ONLY_RE.fullmatch(rhs.strip())
    if only_m is not None:
        return None, only_m.group("formula"), only_m.group("cache")
    val_m = _TABULAR_FORMULA_VAL_RE.fullmatch(rhs)
    if val_m is not None:
        val = val_m.group("val")
        return _decode_tabular_quote_val(val), val_m.group("formula"), "cached"
    return _decode_tabular_quote_val(rhs), None, None


def _decode_tabular_quote_val(val: str) -> str:
    if val.startswith('"') and val.endswith('"'):
        try:
            decoded = json.loads(val)
            if isinstance(decoded, str) and any(
                ch in decoded for ch in ("\n", "\r", "\t")
            ):
                return decoded
        except (ValueError, TypeError):
            pass
    return val


def _parse_tabular_citation(
    citation: dict, document: dict, tab_sources: list[dict]
) -> dict | None:
    """Detect whether ``citation`` targets a tabular cell and extract its locator."""
    has_explicit = any(
        citation.get(k) is not None
        for k in (
            "attachment_id",
            "attachment_sha256",
            "attachment_filename",
            "sheet",
            "cell",
        )
    )
    notices = list(document.get("table_notices") or [])
    if not has_explicit and not tab_sources and not notices:
        return None
    if not has_explicit and citation.get("block_id") is not None:
        if any(
            b["id"] == citation["block_id"] and b["page"] == citation["page"]
            for b in document.get("blocks", [])
        ):
            return None

    quote = str(citation.get("quote") or "")
    file_hint = citation.get("attachment_filename")
    sheet = citation.get("sheet")
    cell = citation.get("cell")
    quoted_literal: str | None = None
    quoted_formula: str | None = None
    quoted_cache: str | None = None
    has_rhs = False

    known_sheets = _known_tabular_sheet_names(document, tab_sources)
    matched_ref = None
    if known_sheets:
        sheet_alt = "|".join(re.escape(s) for s in known_sheets)
        known_re = re.compile(
            rf"(?:^|[\s(:：])(?:(?P<file>[^\s!|]+)!)?(?P<sheet>{sheet_alt})!(?P<cell>[A-Z]+[1-9][0-9]*)(?:\s*=\s*(?P<rhs>.+))?"
        )
        matched_ref = known_re.search(quote)
    if matched_ref is None:
        generic_re = re.compile(
            r"(?:^|[\s(:：])(?:(?P<file>[^\s!|]+)!)?(?P<sheet>[^!\n|=]+?)!(?P<cell>[A-Z]+[1-9][0-9]*)(?:\s*=\s*(?P<rhs>.+))?"
        )
        matched_ref = generic_re.search(quote)

    if matched_ref is not None:
        if not file_hint and matched_ref.group("file"):
            file_hint = matched_ref.group("file").strip()
        if not sheet:
            sheet = matched_ref.group("sheet").strip()
        if not cell:
            cell = matched_ref.group("cell").strip()
        if matched_ref.group("rhs") is not None:
            has_rhs = True
            quoted_literal, quoted_formula, quoted_cache = _split_tabular_rhs(
                matched_ref.group("rhs")
            )
    elif has_explicit:
        if quote:
            quoted_literal = quote
            has_rhs = True
    else:
        return None

    return {
        "attachment_id": citation.get("attachment_id"),
        "attachment_sha256": (
            str(citation["attachment_sha256"]).casefold()
            if citation.get("attachment_sha256")
            else None
        ),
        "file_hint": str(file_hint) if file_hint else None,
        "sheet": str(sheet) if sheet else None,
        "cell": str(cell).upper() if cell else None,
        "quoted_literal": quoted_literal,
        "quoted_formula": quoted_formula,
        "quoted_cache": quoted_cache,
        "has_rhs": has_rhs,
    }


def _matching_notice_for(
    notices: list[dict],
    *,
    attachment_id: str | None = None,
    attachment_sha256: str | None = None,
    file_hint: str | None = None,
    sheet: str | None = None,
) -> dict | None:
    for notice in notices:
        if attachment_id and notice.get("attachment_id") == attachment_id:
            return notice
        if (
            attachment_sha256
            and str(notice.get("attachment_sha256") or "").casefold()
            == attachment_sha256.casefold()
        ):
            return notice
        fname = str(notice.get("filename") or "")
        if (
            file_hint
            and fname
            and (
                fname == file_hint
                or Path(fname).stem == file_hint
                or fname.casefold() == file_hint.casefold()
                or Path(fname).stem.casefold() == file_hint.casefold()
            )
        ):
            return notice
        if sheet and sheet in (notice.get("available_sheets") or []):
            return notice
    return None


def _tabular_literal_matches(quoted: str | None, actual: str | None) -> bool:
    if quoted is None or actual is None:
        return False
    if quoted == actual:
        return True
    if quoted != "" and actual != "" and _quotation(quoted) == _quotation(actual):
        return True
    return False


def _check_tabular_disk_file(ts: dict) -> tuple[bool, str | None]:
    """Verify live attachment & receipt bytes on disk when paths are present."""
    raw_path = ts.get("path")
    if raw_path:
        path = Path(raw_path)
        cur = path
        while True:
            if is_reparse_point(cur):
                return False, "sha256_mismatch"
            if cur.parent == cur:
                break
            cur = cur.parent
        if not path.is_file():
            return False, "missing"
        expected_sha = str(ts.get("attachment_sha256") or "").casefold()
        if expected_sha and sha256_file(path) != expected_sha:
            return False, "sha256_mismatch"
    raw_receipt = ts.get("receipt_path")
    expected_rsha = str(ts.get("receipt_sha256") or "").casefold()
    if raw_receipt and expected_rsha:
        rpath = Path(raw_receipt)
        if is_reparse_point(rpath) or not rpath.is_file():
            return False, "missing"
        if sha256_file(rpath) != expected_rsha:
            return False, "sha256_mismatch"
    return True, None


def _read_authoritative_tabular_disk(
    ts: dict,
    *,
    override_path: str | Path | None = None,
    override_receipt_path: str | Path | None = None,
    parent_pdf_sha256: str | None = None,
) -> tuple[bool, str | None, dict[str, dict] | None, list[dict] | None]:
    """Read and verify authoritative cell index directly from the verified on-disk file."""
    raw_path = override_path or ts.get("path")
    if not raw_path:
        return True, None, None, None
    path = Path(raw_path)
    cur = path
    while True:
        if is_reparse_point(cur):
            return False, "sha256_mismatch", None, None
        if cur.parent == cur:
            break
        cur = cur.parent
    if not path.is_file():
        return False, "missing", None, None
    expected_sha = str(ts.get("attachment_sha256") or "").casefold()
    if expected_sha and sha256_file(path) != expected_sha:
        return False, "sha256_mismatch", None, None

    raw_receipt = override_receipt_path or ts.get("receipt_path")
    expected_rsha = str(ts.get("receipt_sha256") or "").casefold()
    if raw_receipt:
        rpath = Path(raw_receipt)
        rcur = rpath
        while True:
            if is_reparse_point(rcur):
                return False, "sha256_mismatch", None, None
            if rcur.parent == rcur:
                break
            rcur = rcur.parent
        if not rpath.is_file():
            return False, "missing", None, None
        try:
            rbytes = rpath.read_bytes()
        except OSError:
            return False, "missing", None, None
        if expected_rsha and hashlib.sha256(rbytes).hexdigest() != expected_rsha:
            return False, "sha256_mismatch", None, None
        try:
            rec = json.loads(rbytes.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError):
            return False, "sha256_mismatch", None, None
        if not isinstance(rec, dict):
            return False, "sha256_mismatch", None, None
        rec_sha = str(rec.get("sha256") or "").casefold()
        if expected_sha and rec_sha and rec_sha != expected_sha:
            return False, "sha256_mismatch", None, None
        if parent_pdf_sha256 and rec.get("schema") in {
            "aletheia-nexus/local-attachment/v1",
            "aletheia-nexus/attachment-source/v1",
        }:
            parent = rec.get("parent")
            if (
                not isinstance(parent, dict)
                or str(parent.get("pdf_sha256") or "").casefold()
                != parent_pdf_sha256.casefold()
            ):
                return False, "sha256_mismatch", None, None

    suffix = path.suffix.lower()
    if suffix not in {".xlsx", ".csv", ".tsv"}:
        return True, None, None, None
    selected_sheets: list[str] | None = None
    if (
        suffix == ".xlsx"
        and ts.get("unselected_sheets")
        and ts.get("sheets")
        and all(isinstance(s, dict) and s.get("sheet") for s in ts["sheets"])
    ):
        selected_sheets = [str(s["sheet"]) for s in ts["sheets"]]
    try:
        view = (
            read_native_xlsx(path, sheets=selected_sheets)
            if suffix == ".xlsx"
            else read_native_delimited(path)
        )
    except NativeTableLimitError:
        return True, "oversized", None, None
    except (OSError, ValueError):
        return False, "sha256_mismatch", None, None
    if expected_sha and view.get("source_workbook_sha256") != expected_sha:
        return False, "sha256_mismatch", None, None
    return True, None, build_tabular_cell_index(view), summarize_tabular_sheets(view)


def _lookup_resolved_tabular_override(
    resolved_tabular_paths: dict | None,
    doc_id: str,
    ts: dict,
) -> tuple[str | None, str | None]:
    if not resolved_tabular_paths:
        return None, None
    att_id = str(ts.get("attachment_id") or "")
    att_sha = str(ts.get("attachment_sha256") or "").casefold()
    for key in ((doc_id, att_id), (doc_id, att_sha), att_id, att_sha):
        if key and key in resolved_tabular_paths:
            item = resolved_tabular_paths[key]
            if isinstance(item, dict):
                return item.get("path"), item.get("receipt_path")
            return str(item), None
    return None, None


def _resolve_tabular_citation(
    citation: dict,
    document: dict,
    tab_sources: list[dict],
    parsed: dict,
    *,
    verify_disk: bool = False,
    authoritative_disk: bool = True,
    resolved_tabular_paths: dict | None = None,
    _disk_cache: dict[
        tuple[str, str],
        tuple[bool, str | None, dict[str, dict] | None, list[dict] | None],
    ]
    | None = None,
) -> tuple[dict, bool]:
    doc_id = str(document.get("id") or "")
    fallback_paper_id = (
        document.get("_paper_id")
        or (document.get("source") or {}).get("paper_id")
        or doc_id
    )
    all_notices: list[dict] = list(document.get("table_notices") or [])
    for ts in tab_sources:
        for notice in ts.get("table_notices") or []:
            if notice not in all_notices:
                all_notices.append(notice)

    req_att_id = parsed["attachment_id"]
    req_sha = parsed["attachment_sha256"]
    file_hint = parsed["file_hint"]
    sheet = parsed["sheet"]
    cell = parsed["cell"]
    cell_ref = f"{sheet}!{cell}" if sheet and cell else None

    candidates = list(tab_sources)
    selected: dict | None = None
    failure_kind: str | None = None

    if req_att_id:
        by_id = [ts for ts in candidates if ts.get("attachment_id") == req_att_id]
        if not by_id:
            failure_kind = "missing_attachment"
            candidates = []
        else:
            candidates = by_id

    if req_sha and candidates:
        by_sha = [
            ts
            for ts in candidates
            if str(ts.get("attachment_sha256") or "").casefold() == req_sha
        ]
        if not by_sha:
            selected = candidates[0]
            failure_kind = "sha256_mismatch"
            candidates = []
        else:
            candidates = by_sha

    if file_hint and candidates:
        exact_file = [
            ts
            for ts in candidates
            if ts.get("attachment_filename") == file_hint
            or Path(str(ts.get("attachment_filename") or "")).stem == file_hint
        ]
        if not exact_file:
            exact_file = [
                ts
                for ts in candidates
                if str(ts.get("attachment_filename") or "").casefold()
                == file_hint.casefold()
                or Path(str(ts.get("attachment_filename") or "")).stem.casefold()
                == file_hint.casefold()
            ]
        if not exact_file:
            failure_kind = "missing_attachment"
            candidates = []
        else:
            candidates = exact_file

    if candidates and selected is None:
        if len(candidates) == 1:
            selected = candidates[0]
        elif sheet:
            with_sheet = [
                ts
                for ts in candidates
                if any(s.get("sheet") == sheet for s in ts.get("sheets", []))
                or any(
                    c.get("sheet") == sheet for c in ts.get("cell_index", {}).values()
                )
            ]
            if len(with_sheet) == 1:
                selected = with_sheet[0]
            elif len(with_sheet) > 1 and cell_ref:
                matching_val = [
                    ts
                    for ts in with_sheet
                    if cell_ref in ts.get("cell_index", {})
                    and (
                        not parsed["has_rhs"]
                        or _tabular_literal_matches(
                            parsed["quoted_literal"],
                            ts["cell_index"][cell_ref].get("literal_value"),
                        )
                    )
                ]
                if len(matching_val) == 1:
                    selected = matching_val[0]
                elif len(matching_val) > 1:
                    selected = matching_val[0]
                    failure_kind = "ambiguous_attachment"
                else:
                    selected = with_sheet[0]
            elif with_sheet:
                selected = with_sheet[0]
            else:
                selected = candidates[0]
        else:
            selected = candidates[0]

    notice = _matching_notice_for(
        all_notices,
        attachment_id=selected.get("attachment_id") if selected else req_att_id,
        attachment_sha256=(selected.get("attachment_sha256") if selected else req_sha),
        file_hint=file_hint
        or (selected.get("attachment_filename") if selected else None),
        sheet=sheet,
    )

    if selected is None:
        reading = (
            "tabular-cell-mismatch"
            if failure_kind == "sha256_mismatch"
            else "tabular-cell-unverified"
        )
        located = {
            **citation,
            "source_artifact_id": document["source"]["artifact_id"],
            "parsed_artifact_id": document.get("parsed_artifact_id"),
            "pdf_sha256": document["source"]["pdf_sha256"],
            "bbox": None,
            "source_kind": "tabular_cell",
            "locator_kind": "tabular_cell",
            "parent_paper_id": fallback_paper_id,
            "attachment_id": req_att_id
            or (notice.get("attachment_id") if notice else None),
            "attachment_filename": file_hint
            or (notice.get("filename") if notice else None),
            "attachment_sha256": req_sha
            or (notice.get("attachment_sha256") if notice else None),
            "receipt_sha256": None,
            "sheet": sheet,
            "cell": cell,
            "cell_ref": cell_ref,
            "literal_value": None,
            "formula": parsed["quoted_formula"],
            "cached_value": None,
            "cache_state": parsed["quoted_cache"],
            "value_kind": None,
            "unit": None,
            "table_notice": notice,
            "reading": reading,
            "support": "not-verified",
            "scientific_support": "not-verified",
        }
        return located, True

    att_sha = str(selected.get("attachment_sha256") or "")
    stored_cell_index = selected.get("cell_index") or {}
    disk_ok = True
    disk_err: str | None = None
    disk_cell_index: dict[str, dict] | None = None
    disk_sheets: list[dict] | None = None
    if verify_disk or authoritative_disk:
        cache_key = (doc_id, str(selected.get("attachment_id") or att_sha))
        if _disk_cache is not None and cache_key in _disk_cache:
            disk_ok, disk_err, disk_cell_index, disk_sheets = _disk_cache[cache_key]
        else:
            override_p, override_rp = _lookup_resolved_tabular_override(
                resolved_tabular_paths, doc_id, selected
            )
            disk_ok, disk_err, disk_cell_index, disk_sheets = (
                _read_authoritative_tabular_disk(
                    selected,
                    override_path=override_p,
                    override_receipt_path=override_rp,
                    parent_pdf_sha256=(document.get("source") or {}).get("pdf_sha256"),
                )
            )
            if _disk_cache is not None:
                _disk_cache[cache_key] = (
                    disk_ok,
                    disk_err,
                    disk_cell_index,
                    disk_sheets,
                )

    cell_index = disk_cell_index if disk_cell_index is not None else stored_cell_index
    effective_sheets = (
        disk_sheets if disk_sheets is not None else list(selected.get("sheets") or [])
    )
    cell_entry = cell_index.get(cell_ref) if cell_ref else None
    stored_entry = stored_cell_index.get(cell_ref) if cell_ref else None
    stored_contradicts_disk = bool(
        disk_cell_index is not None
        and cell_ref
        and cell_ref in stored_cell_index
        and tabular_cells_discrepancies(
            {cell_ref: stored_cell_index[cell_ref]}, disk_cell_index
        )
    )
    preserve_notes_only_value_kind = bool(
        not selected.get("path")
        and stored_entry is not None
        and cell_entry is not None
        and not stored_contradicts_disk
    )

    if (
        failure_kind == "sha256_mismatch"
        or selected.get("integrity_error")
        or selected.get("sha256_mismatch")
    ):
        reading = "tabular-cell-mismatch"
        review = True
    elif selected.get("missing"):
        reading = "tabular-cell-unverified"
        review = True
    elif failure_kind == "ambiguous_attachment":
        reading = "tabular-cell-unverified"
        review = True
    elif verify_disk and not disk_ok:
        reading = (
            "tabular-cell-mismatch"
            if disk_err == "sha256_mismatch"
            else "tabular-cell-unverified"
        )
        review = True
    else:
        known_sheets = {
            str(s.get("sheet")) for s in effective_sheets if s.get("sheet")
        } | {str(c.get("sheet")) for c in cell_index.values() if c.get("sheet")}
        unselected = {
            str(s.get("sheet"))
            for s in selected.get("unselected_sheets", [])
            if s.get("sheet")
        }
        if not sheet or not cell or sheet in unselected or sheet not in known_sheets:
            reading = "tabular-cell-unverified"
            review = True
        elif cell_entry is None or cell_entry.get("is_blank"):
            reading = "tabular-cell-unverified"
            review = True
        elif cell_entry.get("cache_state") in {"missing", "empty"} or (
            cell_entry.get("formula") is not None
            and cell_entry.get("literal_value") is None
        ):
            reading = "tabular-cell-unverified"
            review = True
        elif (
            parsed["quoted_formula"] is not None
            and cell_entry.get("formula") is not None
            and parsed["quoted_formula"] != cell_entry.get("formula")
        ):
            reading = "tabular-cell-mismatch"
            review = True
        elif parsed["has_rhs"] and not _tabular_literal_matches(
            parsed["quoted_literal"], cell_entry.get("literal_value")
        ):
            reading = "tabular-cell-mismatch"
            review = True
        elif stored_contradicts_disk:
            reading = "tabular-cell-mismatch"
            review = True
        else:
            reading = "tabular-cell-located"
            review = False

    located = {
        **citation,
        "source_artifact_id": document["source"]["artifact_id"],
        "parsed_artifact_id": document.get("parsed_artifact_id"),
        "pdf_sha256": document["source"]["pdf_sha256"],
        "bbox": None,
        "source_kind": "tabular_cell",
        "locator_kind": "tabular_cell",
        "parent_paper_id": selected.get("paper_id") or fallback_paper_id,
        "attachment_id": selected.get("attachment_id"),
        "attachment_filename": selected.get("attachment_filename"),
        "attachment_sha256": att_sha or None,
        "receipt_sha256": selected.get("receipt_sha256"),
        "sheet": sheet,
        "cell": cell,
        "cell_ref": cell_ref,
        "literal_value": cell_entry.get("literal_value") if cell_entry else None,
        "formula": cell_entry.get("formula")
        if cell_entry
        else parsed["quoted_formula"],
        "cached_value": cell_entry.get("cached_value") if cell_entry else None,
        "cache_state": (
            cell_entry.get("cache_state") if cell_entry else parsed["quoted_cache"]
        ),
        "value_kind": (
            stored_entry.get("value_kind")
            if preserve_notes_only_value_kind and stored_entry is not None
            else (cell_entry.get("value_kind") if cell_entry else None)
        ),
        "unit": cell_entry.get("unit") if cell_entry else None,
        "table_notice": notice,
        "reading": reading,
        "support": "not-verified",
        "scientific_support": "not-verified",
    }
    return located, review


def verify_tabular_sources_on_disk(
    result_or_package: dict,
    *,
    resolved_tabular_paths: dict | None = None,
) -> dict:
    """Verify tabular attachment SHA-256, receipt, parent binding, and live cell truth without mutating artifacts."""
    package = (
        result_or_package.get("package")
        if "package" in result_or_package
        else result_or_package
    )
    attachments: list[dict] = []
    all_ok = True
    by_att_key: dict[tuple[str, str], dict] = {}
    disk_cells_by_att: dict[tuple[str, str], dict[str, dict]] = {}
    for doc in (package or {}).get("documents", []):
        doc_id = str(doc.get("id") or "")
        parent_pdf_sha = (doc.get("source") or {}).get("pdf_sha256")
        for ts in _document_tabular_sources(doc):
            override_p, override_rp = _lookup_resolved_tabular_override(
                resolved_tabular_paths, doc_id, ts
            )
            ok, err, disk_cells, _ = _read_authoritative_tabular_disk(
                ts,
                override_path=override_p,
                override_receipt_path=override_rp,
                parent_pdf_sha256=parent_pdf_sha,
            )
            discrepancies: list[dict] = []
            if ok and disk_cells is not None and ts.get("cell_index"):
                discrepancies = tabular_cells_discrepancies(
                    ts["cell_index"], disk_cells
                )
                if discrepancies:
                    ok = False
                    err = "value_mismatch"
            if not ok:
                all_ok = False
            row = {
                "source_id": doc.get("id"),
                "paper_id": ts.get("paper_id"),
                "attachment_id": ts.get("attachment_id"),
                "attachment_filename": ts.get("attachment_filename"),
                "attachment_sha256": ts.get("attachment_sha256"),
                "receipt_sha256": ts.get("receipt_sha256"),
                "path": override_p or ts.get("path"),
                "receipt_path": override_rp or ts.get("receipt_path"),
                "status": "verified" if ok else (err or "mismatch"),
                "ok": ok,
            }
            if discrepancies:
                row["cell_discrepancies"] = discrepancies[:5]
            attachments.append(row)
            if ts.get("attachment_id"):
                k_id = (doc_id, str(ts["attachment_id"]))
                by_att_key[k_id] = row
                if disk_cells is not None:
                    disk_cells_by_att[k_id] = disk_cells
            if ts.get("attachment_sha256"):
                k_sha = (doc_id, str(ts["attachment_sha256"]).casefold())
                by_att_key[k_sha] = row
                if disk_cells is not None:
                    disk_cells_by_att[k_sha] = disk_cells

    checked_citations: list[dict] = []
    doc_map = {str(d.get("id") or ""): d for d in (package or {}).get("documents", [])}
    for cit in (result_or_package.get("validation") or {}).get("citations", []):
        if cit.get("source_kind") != "tabular_cell":
            continue
        sid = str(cit.get("source_id") or "")
        k_id = (sid, str(cit.get("attachment_id") or ""))
        k_sha = (sid, str(cit.get("attachment_sha256") or "").casefold())
        match = by_att_key.get(k_id) or by_att_key.get(k_sha)
        disk_cells = disk_cells_by_att.get(k_id) or disk_cells_by_att.get(k_sha)
        ok = True if match is None else bool(match["ok"])
        status = "verified" if (match is None or ok) else str(match["status"])
        effective_reading = cit.get("reading")
        disk_literal_value = None
        if disk_cells is not None and cit.get("cell_ref"):
            disk_cell = disk_cells.get(str(cit["cell_ref"]))
            if disk_cell is not None:
                disk_literal_value = disk_cell.get("literal_value")
                stored_lit = cit.get("literal_value")
                doc = doc_map.get(sid) or {}
                parsed = _parse_tabular_citation(
                    cit, doc, _document_tabular_sources(doc)
                )
                quoted_lit = parsed.get("quoted_literal") if parsed else None
                has_rhs = bool(parsed and parsed.get("has_rhs"))
                lit_conflict = stored_lit is not None and not _tabular_literal_matches(
                    str(stored_lit), disk_literal_value
                )
                quote_conflict = has_rhs and not _tabular_literal_matches(
                    quoted_lit, disk_literal_value
                )
                if lit_conflict or (
                    quote_conflict and cit.get("reading") == "tabular-cell-located"
                ):
                    ok = False
                    status = "value_mismatch"
                    effective_reading = "tabular-cell-mismatch"
        if not ok:
            all_ok = False
            if status in {"sha256_mismatch", "value_mismatch"}:
                effective_reading = "tabular-cell-mismatch"
            else:
                effective_reading = "tabular-cell-unverified"
        cit_entry = {
            "source_id": sid,
            "attachment_id": cit.get("attachment_id"),
            "attachment_sha256": cit.get("attachment_sha256"),
            "cell_ref": cit.get("cell_ref"),
            "status": status,
            "ok": ok,
            "reading": effective_reading,
        }
        if disk_literal_value is not None:
            cit_entry["disk_literal_value"] = disk_literal_value
        checked_citations.append(cit_entry)
    return {
        "ok": all_ok,
        "state": "verified" if all_ok else "review_required",
        "attachments": attachments,
        "citations": checked_citations,
    }


def _quotation(text: str) -> str:
    # Only presentation ligatures and whitespace are equivalent here. Do not use
    # NFKC: it collapses scientifically distinct superscripts/subscripts and units.
    return " ".join(
        text.translate(
            str.maketrans(
                {
                    "ﬀ": "ff",
                    "ﬁ": "fi",
                    "ﬂ": "fl",
                    "ﬃ": "ffi",
                    "ﬄ": "ffl",
                    "ﬅ": "st",
                    "ﬆ": "st",
                }
            )
        ).split()
    )


def _citation_search_documents(document: dict, documents: list[dict]) -> list[dict]:
    """Search siblings only when both parent identifiers resolve to one main."""
    source = document["source"]
    role = source.get("document_role")
    if role == "ARTICLE":
        parent = source
    elif role == "SUPPLEMENT":
        parent = source.get("parent") or {}
    else:
        return [document]
    key = (parent.get("pdf_sha256"), parent.get("article_id"))
    if not all(key):
        return [document]
    mains = [
        d
        for d in documents
        if d["source"].get("document_role") == "ARTICLE"
        and (d["source"].get("pdf_sha256"), d["source"].get("article_id")) == key
    ]
    if len(mains) != 1:
        return [document]
    family = []
    for candidate in documents:
        if candidate["id"] == document["id"]:
            continue
        source = candidate["source"]
        parent = source.get("parent") or {}
        if candidate is mains[0] or (
            source.get("document_role") == "SUPPLEMENT"
            and (parent.get("pdf_sha256"), parent.get("article_id")) == key
        ):
            family.append(candidate)
    return [document, *sorted(family, key=lambda d: d["id"])]


def _matching_locations(citation: dict, documents: list[dict]) -> list[dict]:
    """Offer at most three literal locations, not a repair or proof of support."""
    document = next((d for d in documents if d["id"] == citation["source_id"]), None)
    quotation = _quotation(citation["quote"])
    if document is None or not quotation:
        return []
    matches = []
    for candidate in _citation_search_documents(document, documents):
        for block in candidate["blocks"]:
            if block["page"] not in candidate["pages_requested"]:
                continue
            if quotation in _quotation(block["text"]):
                matches.append(
                    {
                        "source_id": candidate["id"],
                        "block_id": block["id"],
                        "page": block["page"],
                    }
                )
                if len(matches) == 3:
                    return matches
    return matches


def resolve_citation_source_ids(
    response: dict, package: dict, *, version: int = 1
) -> tuple[dict, list[dict]]:
    """Resolve identifiers with explicit legacy or same-source location replay.

    Version 1 resolves only an impossible source page with an exact family
    page/block/quote. Page, block, quote and science stay unchanged; the link
    remains unconfirmed. A quote may cross its original anchor and immediately
    following same-page block, with that basis retained in the reversible trace.

    Version 2 additionally restores page/block for a unique literal quote in the
    same supplied source. A correct anchor stays put. Version 1 remains the exact
    legacy replay behavior for saved results; neither version verifies support.
    """
    if version not in (1, 2):
        raise ValueError("unsupported citation resolution version")
    adjusted = deepcopy(response)
    documents = {d["id"]: d for d in package["documents"]}
    changes = []

    def visit(value, path):
        if isinstance(value, list):
            for index, item in enumerate(value):
                visit(item, [*path, index])
        elif isinstance(value, dict):
            for key, child in value.items():
                if key != "citations":
                    visit(child, [*path, key])
                    continue
                for index, citation in enumerate(child):
                    document = documents.get(citation["source_id"])
                    if (
                        document is None
                        or citation["block_id"] is None
                        or document["source"].get("page_count") is None
                        or citation["page"] <= document["source"]["page_count"]
                    ):
                        continue
                    quote = _quotation(citation["quote"])
                    if not quote:
                        continue
                    matches = []
                    for candidate in _citation_search_documents(
                        document, package["documents"]
                    ):
                        if (
                            candidate["id"] == document["id"]
                            or citation["page"] not in candidate["pages_requested"]
                        ):
                            continue
                        basis = _source_quote_basis(citation, quote, candidate)
                        if basis is not None:
                            matches.append((candidate, basis))
                    if len(matches) == 1:
                        candidate, basis = matches[0]
                        before = deepcopy(citation)
                        citation["source_id"] = candidate["id"]
                        changes.append(
                            {
                                "path": [*path, "citations", index],
                                "before": before,
                                "after": deepcopy(citation),
                                "reason": (
                                    "impossible_source_page_unique_family_adjacent_block_quote"
                                    if basis
                                    else "impossible_source_page_unique_family_page_block_quote"
                                ),
                                **({"evidence": basis} if basis else {}),
                            }
                        )

    visit(adjusted, [])
    if version == 2:
        _resolve_same_source_locations(adjusted, documents, changes)
    return adjusted, changes


def _resolve_same_source_locations(
    response: dict, documents: dict[str, dict], changes: list[dict]
) -> None:
    """Correct only a unique supplied block's locator, never its scientific text."""

    def visit(value, path):
        if isinstance(value, list):
            for index, item in enumerate(value):
                visit(item, [*path, index])
        elif isinstance(value, dict):
            for key, child in value.items():
                if key != "citations":
                    visit(child, [*path, key])
                    continue
                for index, citation in enumerate(child):
                    document = documents.get(citation["source_id"])
                    if document is None:
                        continue
                    tab_sources = _document_tabular_sources(document)
                    if (
                        _parse_tabular_citation(citation, document, tab_sources)
                        is not None
                    ):
                        continue
                    quote = _quotation(citation["quote"])
                    if not quote or "..." in quote or "…" in quote:
                        continue
                    # A correct anchor stays put even if its quote occurs again.
                    if any(
                        block["page"] in document["pages_requested"]
                        and (block["page"], block["id"])
                        == (citation["page"], citation["block_id"])
                        and quote in _quotation(block["text"])
                        for block in document["blocks"]
                    ):
                        continue
                    # Passing just this source prevents the family fallback.
                    matches = _matching_locations(citation, [document])
                    if len(matches) != 1:
                        continue
                    location = matches[0]
                    block = next(
                        b
                        for b in document["blocks"]
                        if (b["page"], b["id"])
                        == (location["page"], location["block_id"])
                    )
                    normalized = _quotation(block["text"])
                    start = normalized.find(quote)
                    if normalized.find(quote, start + 1) != -1:
                        continue  # Repeated occurrences within one block are ambiguous.
                    before = deepcopy(citation)
                    after = {
                        **citation,
                        "page": location["page"],
                        "block_id": location["block_id"],
                    }
                    child[index] = after
                    changes.append(
                        {
                            "path": [*path, "citations", index],
                            "before": before,
                            "after": deepcopy(after),
                            "reason": "same_source_unique_literal_quote_location",
                            "evidence": {
                                "page": block["page"],
                                "block_id": block["id"],
                                "block_text_sha256": digest(block["text"]),
                                "normalized_quote_span": [start, start + len(quote)],
                                "match_mode": "same_source_single_block_unique_quote",
                            },
                        }
                    )

    visit(response, [])


def _source_quote_basis(citation: dict, quote: str, document: dict) -> dict | None:
    """Return {} for the legacy single-block match, otherwise a literal span proof."""
    blocks = document["blocks"]
    anchors = [
        (i, block)
        for i, block in enumerate(blocks)
        if (block["id"], block["page"]) == (citation["block_id"], citation["page"])
    ]
    if any(quote in _quotation(block["text"]) for _, block in anchors):
        return {}  # Preserve old traces byte-for-byte.
    if len(anchors) != 1:
        return None
    for i, block in anchors:
        left = _quotation(block["text"])
        if i + 1 >= len(blocks) or blocks[i + 1]["page"] != block["page"]:
            continue
        following = blocks[i + 1]
        right = _quotation(following["text"])
        joins = [(left + " " + right, "same_page_adjacent_blocks_whitespace", 1)]
        if (
            len(left) >= 2
            and left.endswith("-")
            and left[-2] in ascii_letters
            and right
            and right[0] in ascii_lowercase
        ):
            # Only this actual block boundary is joined. Keep the literal hyphen;
            # do not normalize in-block text, scientific symbols, digits or units.
            joins.append((left + right, "same_page_adjacent_blocks_line_end_hyphen", 0))
        for combined, mode, separator in joins:
            start = combined.find(quote)
            if 0 <= start < len(left) and start + len(quote) > len(left) + separator:
                return {
                    "page": block["page"],
                    "block_ids": [block["id"], following["id"]],
                    "block_text_sha256": [
                        digest(block["text"]),
                        digest(following["text"]),
                    ],
                    "match_mode": mode,
                }
    return None


def check_response(
    response: dict,
    task: dict,
    package: dict,
    *,
    comparison: bool = False,
    verify_disk: bool = False,
    authoritative_disk: bool = True,
    resolved_tabular_paths: dict | None = None,
) -> dict:
    validate(
        response,
        response_schema(task, comparison=comparison, tabular_locators=True),
        "response",
    )
    if (
        not response.get("records")
        and not response["claims"]
        and not response["issues"]
        and not response.get("requests")
    ):
        raise ProcessingError("empty_result_without_explanation")
    documents = {d["id"]: d for d in package["documents"]}
    tabular_by_doc = {
        did: _document_tabular_sources(doc) for did, doc in documents.items()
    }
    disk_cache: dict[
        tuple[str, str],
        tuple[bool, str | None, dict[str, dict] | None, list[dict] | None],
    ] = {}
    image_pages = {(i["source_id"], i["page"]) for i in package["images"]}
    locations = []

    citation_errors = {}

    def locate_citation(citation: dict) -> bool:
        review = False
        document = documents.get(citation["source_id"])
        if document is None:
            raise ProcessingError("invalid_citation")
        tab_sources = tabular_by_doc.get(citation["source_id"], [])
        parsed_tab = _parse_tabular_citation(citation, document, tab_sources)
        if parsed_tab is not None:
            if citation["page"] < 1 or (
                document.get("source", {}).get("page_count") is not None
                and citation["page"] > document["source"]["page_count"]
            ):
                raise ProcessingError("invalid_citation")
            located, tab_review = _resolve_tabular_citation(
                citation,
                document,
                tab_sources,
                parsed_tab,
                verify_disk=verify_disk,
                authoritative_disk=authoritative_disk,
                resolved_tabular_paths=resolved_tabular_paths,
                _disk_cache=disk_cache,
            )
            locations.append(located)
            return tab_review
        if citation["page"] not in document["pages_requested"]:
            raise ProcessingError("invalid_citation")
        block = next(
            (
                b
                for b in document["blocks"]
                if b["id"] == citation["block_id"] and b["page"] == citation["page"]
            ),
            None,
        )
        reading = "parsed"
        if block is None:
            visual = (citation["source_id"], citation["page"]) in image_pages
            if not visual and not any(
                b["page"] == citation["page"] for b in document["blocks"]
            ):
                raise ProcessingError("invalid_citation")
            # A real supplied page is a usable reading link even when the model
            # omits/misidentifies a block. Preserve its reading, without claiming
            # that the page supports it or silently substituting another block.
            review = True
            reading = (
                "visual-unverified"
                if visual and citation["block_id"] is None
                else "page-unverified"
            )
        else:
            quotation = _quotation(citation["quote"])
            if not quotation or quotation not in _quotation(block["text"]):
                correction = next(
                    (
                        c
                        for c in document["corrections"]
                        if quotation
                        and c["block_id"] == block["id"]
                        and quotation in _quotation(c["replacement"])
                    ),
                    None,
                )
                reading = (
                    "human-correction-overlay"
                    if correction
                    else "parsed-quotation-unverified"
                )
                review = True
            review |= bool(block.get("uncertain"))
        locations.append(
            {
                **citation,
                "source_artifact_id": document["source"]["artifact_id"],
                "parsed_artifact_id": document["parsed_artifact_id"],
                "pdf_sha256": document["source"]["pdf_sha256"],
                "bbox": block["evidence"]["bbox"] if block else None,
                "reading": reading,
                "support": "not-verified",
            }
        )
        return review

    def citations(items: list[dict], *, required: bool = True) -> bool:
        if required and not items:
            return True
        review = False
        for citation in items:
            try:
                review |= locate_citation(citation)
            except ProcessingError as exc:
                key = digest(citation)
                if key in citation_errors:
                    continue
                citation_errors[key] = {
                    "code": exc.code,
                    "citation": citation,
                    **(exc.diagnostics or {}),
                }
                if exc.code in {"invalid_citation", "quotation_not_in_source"}:
                    citation_errors[key]["exact_quote_locations"] = _matching_locations(
                        citation, package["documents"]
                    )
        return review

    states = {}
    seen = set()
    for record in response.get("records", []):
        if (
            not record["id"].strip()
            or record["id"] in seen
            or not record["subject"].strip()
            or not record["stage"].strip()
        ):
            raise ProcessingError("invalid_record_identity")
        seen.add(record["id"])
        steps = record["steps"]
        step_ids = {s["id"] for s in steps}
        if (
            len(step_ids) != len(steps)
            or "" in step_ids
            or [s["order"] for s in steps] != list(range(1, len(steps) + 1))
        ):
            raise ProcessingError("invalid_step_order")
        review = False
        insufficient = False
        for step in steps:
            if not step["description"].strip():
                raise ProcessingError("empty_step")
            review |= citations(step["citations"]) or step["nature"] != "reported"
        definitions = {f["id"]: f for f in task["fields"]}
        for field_id, field in record["fields"].items():
            if not set(field["step_ids"]) <= step_ids:
                raise ProcessingError(
                    "invalid_step_reference",
                    {
                        "record_id": record["id"],
                        "field_id": field_id,
                        "unknown_step_ids": sorted(set(field["step_ids"]) - step_ids),
                        "available_step_ids": sorted(step_ids),
                        "validation": (
                            "Use only IDs of steps in this record where the field "
                            "actually applies. Use [] when no corresponding step "
                            "is reported; do not invent steps to satisfy validation."
                        ),
                    },
                )
            if field["status"] == "not_reported":
                if (
                    field["value"] is not None
                    or field["raw_value"] is not None
                    or field["unit"] is not None
                ):
                    raise ProcessingError(
                        "invented_missing_value",
                        {
                            "record_id": record["id"],
                            "field_id": field_id,
                            "validation": (
                                "For status not_reported, value, raw_value and unit "
                                "must all be JSON null. Put missing-information "
                                "explanations in context. If the source reports a "
                                "qualitative condition, preserve it with its citation "
                                "and an appropriate status instead."
                            ),
                        },
                    )
                insufficient = True
                citations(field["citations"], required=False)
            else:
                review |= citations(field["citations"])
                needs_raw = field["status"] == "normalized" or definitions[field_id][
                    "type"
                ] in {"number", "integer", "boolean"}
                if field["status"] in {"reported", "normalized"} and (
                    field["value"] is None or (needs_raw and not field["raw_value"])
                ):
                    raise ProcessingError("missing_original_value")
                if field["status"] in {"reported", "normalized"} and (
                    isinstance(field["value"], str)
                    and not field["value"].strip()
                    or isinstance(field["value"], list)
                    and not field["value"]
                ):
                    raise ProcessingError("empty_reported_value")
                if field["nature"] is None:
                    raise ProcessingError(
                        "missing_field_nature",
                        {
                            "record_id": record["id"],
                            "field_id": field_id,
                            "validation": (
                                "Nature may be JSON null only for status "
                                "not_reported with null value, raw_value and unit. "
                                "Otherwise use reported, author_interpretation "
                                "or ai_synthesis without changing the scientific content."
                            ),
                        },
                    )
                review |= field["status"] != "reported" or field["nature"] != "reported"
            if field["status"] == "normalized" and not field["context"].strip():
                raise ProcessingError("normalization_requires_explanation")
        states[record["id"]] = (
            "evidence_insufficient"
            if insufficient
            else "review_required"
            if review
            else "source_located"
        )
    claim_states = {}
    for index, claim in enumerate(response["claims"]):
        if not claim["text"].strip():
            raise ProcessingError("empty_claim")
        start = len(locations)
        citations(claim["citations"])
        if not claim["citations"] or any(
            c["reading"]
            in {
                "page-unverified",
                "parsed-quotation-unverified",
                "tabular-cell-mismatch",
                "tabular-cell-unverified",
            }
            or not c["quote"].strip()
            for c in locations[start:]
        ):
            claim_states[str(index)] = "review_required"
    unresolved_issues = {}
    for index, issue in enumerate(response["issues"]):
        source = documents.get(issue["source_id"])
        if source is None or (
            issue["page"] is not None
            and not 1 <= issue["page"] <= source["source"]["page_count"]
        ):
            # Auxiliary diagnoses are retained verbatim even when their link is
            # wrong. They neither validate a source nor invalidate unrelated,
            # correctly located scientific fields. Do not guess another page/SI.
            unresolved_issues[str(index)] = {
                "state": "review_required",
                "source_id": issue["source_id"],
                "page": issue["page"],
                "reason": "unknown_source" if source is None else "page_out_of_range",
            }
    for request in response.get("requests", []):
        source = documents.get(request["source_id"])
        if (
            source is None
            or not request["reason"].strip()
            or any(
                not 1 <= p <= source["source"]["page_count"] for p in request["pages"]
            )
        ):
            raise ProcessingError("invalid_supplement_request")
    if citation_errors:
        errors = list(citation_errors.values())
        raise ProcessingError(
            errors[0]["code"],
            {
                "errors": errors,
                "validation": "Fix all listed citation errors against supplied evidence; retain original scientific meanings. exact_quote_locations lists up to three literal matches, preferring the same supplied document, then supplied main/supplement documents with matching parent PDF and article identities. These locations are not proof that they support the claim. Reassess context before citing. Do not invent evidence.",
            },
        )
    if any(i["kind"] == "conflict" for i in response["issues"]):
        states = {key: "conflict" for key in states}
    elif unresolved_issues:
        states = {
            key: "review_required" if state == "source_located" else state
            for key, state in states.items()
        }
    checked = {
        "record_states": states,
        "citations": locations,
        "scientific_support": "not-verified",
        "absence_scope": "supplied_material_only",
    }
    if claim_states:
        checked["claim_states"] = claim_states
    if unresolved_issues:
        checked["unresolved_issue_locations"] = unresolved_issues
    return checked


def seal_result(result: dict) -> dict:
    result.pop("artifact_id", None)
    result["artifact_id"] = "an:extraction:sha256:" + digest(result)
    return result


def assign_record_ids(response: dict) -> tuple[dict, list[dict]]:
    """Give rows usable local identifiers without changing research content."""
    response = deepcopy(response)
    records = response.get("records", [])
    occupied = {record["id"] for record in records}
    seen, changes = set(), []
    for index, record in enumerate(records):
        original = record["id"]
        if not original.strip() or original in seen:
            stem = f"record-{index + 1}"
            identifier = stem
            suffix = 2
            while identifier in occupied:
                identifier = f"{stem}-{suffix}"
                suffix += 1
            record["id"] = identifier
            occupied.add(identifier)
            changes.append(
                {"record_index": index, "before": original, "after": identifier}
            )
        seen.add(record["id"])
    return response, changes


def make_result(
    task: dict,
    package: dict,
    provider: dict,
    response: dict,
    *,
    comparison: bool = False,
) -> dict:
    validate(
        response,
        response_schema(task, comparison=comparison, tabular_locators=True),
        "response",
    )
    response, adjustments = resolve_citation_source_ids(response, package, version=2)
    result = {
        "schema": RESULT_SCHEMA,
        "task": deepcopy(task),
        "package": deepcopy(package),
        "provider": provider,
        "response": response,
        "comparison": comparison,
        "history": [],
    }
    if adjustments:
        # Source-ID-only corrections retain the old trace bytes and replay mode.
        version = (
            2
            if any(
                change["reason"] == "same_source_unique_literal_quote_location"
                for change in adjustments
            )
            else 1
        )
        result["citation_source_resolution"] = {
            "version": version,
            "changes": adjustments,
        }
    result["validation"] = _review_validation(result)
    return seal_result(result)


_LEGACY_PDF_CITATION_KEYS = frozenset(
    {
        "source_id",
        "block_id",
        "page",
        "quote",
        "source_artifact_id",
        "parsed_artifact_id",
        "pdf_sha256",
        "bbox",
        "reading",
        "support",
    }
)


def _is_legacy_tabular_citation_pair(stored: dict, expected: dict) -> bool:
    """True when ``stored`` is a pre-T10 unverified-page entry for a T10 tabular cell."""
    if not isinstance(stored, dict) or not isinstance(expected, dict):
        return False
    if "source_kind" in stored or "locator_kind" in stored:
        return False
    if expected.get("source_kind") != "tabular_cell":
        return False
    if set(stored.keys()) != _LEGACY_PDF_CITATION_KEYS:
        return False
    if (
        stored.get("reading") not in {"page-unverified", "visual-unverified"}
        or stored.get("block_id") is not None
        or stored.get("bbox") is not None
        or stored.get("support") != "not-verified"
    ):
        return False
    return all(
        stored.get(k) == expected.get(k)
        for k in (
            "source_id",
            "page",
            "quote",
            "source_artifact_id",
            "parsed_artifact_id",
            "pdf_sha256",
        )
    )


def _item_citations(item: dict) -> list[dict]:
    cits: list[dict] = []
    for field in (item.get("fields") or {}).values():
        if isinstance(field, dict):
            cits.extend(field.get("citations") or [])
    for step in item.get("steps") or []:
        if isinstance(step, dict):
            cits.extend(step.get("citations") or [])
    cits.extend(item.get("citations") or [])
    return cits


def _matches_legacy_tabular_validation(
    result: dict, stored: object, expected: dict
) -> bool:
    """Allow pre-T10 (3a4e79e) tabular-SI validations without weakening tamper checks."""
    if not isinstance(stored, dict):
        return False
    allowed_keys = {
        "record_states",
        "citations",
        "scientific_support",
        "absence_scope",
        "claim_states",
        "unresolved_issue_locations",
    }
    if not set(stored.keys()) <= allowed_keys:
        return False
    for key in ("scientific_support", "absence_scope", "unresolved_issue_locations"):
        if stored.get(key) != expected.get(key):
            return False

    stored_cits = stored.get("citations")
    expected_cits = expected.get("citations")
    if (
        not isinstance(stored_cits, list)
        or not isinstance(expected_cits, list)
        or len(stored_cits) != len(expected_cits)
    ):
        return False

    upgraded_sigs: set[tuple[str, int, str]] = set()
    for s_cit, e_cit in zip(stored_cits, expected_cits):
        if s_cit == e_cit:
            continue
        if _is_legacy_tabular_citation_pair(s_cit, e_cit):
            upgraded_sigs.add(
                (str(s_cit["source_id"]), int(s_cit["page"]), str(s_cit["quote"]))
            )
            continue
        return False
    if not upgraded_sigs:
        return False

    stored_records = stored.get("record_states")
    expected_records = expected.get("record_states")
    if not isinstance(stored_records, dict) or not isinstance(expected_records, dict):
        return False
    if set(stored_records.keys()) != set(expected_records.keys()):
        return False
    records_by_id = {
        r["id"]: r for r in result.get("response", {}).get("records", []) if "id" in r
    }
    for rid, exp_state in expected_records.items():
        s_state = stored_records[rid]
        if s_state == exp_state:
            continue
        if exp_state == "source_located" and s_state == "review_required":
            rec = records_by_id.get(rid)
            if rec and any(
                (str(c.get("source_id")), int(c.get("page", 0)), str(c.get("quote")))
                in upgraded_sigs
                for c in _item_citations(rec)
            ):
                continue
        return False

    stored_claims = stored.get("claim_states") or {}
    expected_claims = expected.get("claim_states") or {}
    if not isinstance(stored_claims, dict) or not isinstance(expected_claims, dict):
        return False
    claims = result.get("response", {}).get("claims", [])
    for idx_str in set(stored_claims.keys()) | set(expected_claims.keys()):
        s_cstate = stored_claims.get(idx_str)
        e_cstate = expected_claims.get(idx_str)
        if s_cstate == e_cstate:
            continue
        if (
            e_cstate is None
            and s_cstate == "review_required"
            and idx_str.isdigit()
            and int(idx_str) < len(claims)
            and any(
                (str(c.get("source_id")), int(c.get("page", 0)), str(c.get("quote")))
                in upgraded_sigs
                for c in _item_citations(claims[int(idx_str)])
            )
        ):
            continue
        return False

    return True


def _matches_legacy_stored_cell_validation(
    result: dict, stored: object, expected_live: dict
) -> bool:
    """Allow read-only inspection/revision of pre-fix results whose stored cells drifted from disk.

    Never weakens tamper checks: stored validation must match the result's own sealed
    package byte-for-byte, and every difference vs live disk must be a tabular_cell
    discrepancy. Revising or verify_disk=True still enforces live disk ground truth.
    """
    if not isinstance(stored, dict):
        return False
    expected_stored = _review_validation(result, authoritative_disk=False)
    if stored != expected_stored:
        return False
    stored_cits = stored.get("citations") or []
    live_cits = expected_live.get("citations") or []
    if len(stored_cits) != len(live_cits):
        return False
    saw_tabular_diff = False
    for s_cit, l_cit in zip(stored_cits, live_cits):
        if s_cit == l_cit:
            continue
        if (
            isinstance(s_cit, dict)
            and isinstance(l_cit, dict)
            and s_cit.get("source_kind") == "tabular_cell"
            and l_cit.get("source_kind") == "tabular_cell"
        ):
            saw_tabular_diff = True
            continue
        return False
    return saw_tabular_diff


def verify_result(
    result: dict,
    *,
    verify_disk: bool = False,
    resolved_tabular_paths: dict | None = None,
) -> None:
    payload = {k: v for k, v in result.items() if k != "artifact_id"}
    if result.get("schema") != RESULT_SCHEMA or result.get(
        "artifact_id"
    ) != "an:extraction:sha256:" + digest(payload):
        raise ValueError("result identity mismatch")
    expected = _review_validation(
        result,
        authoritative_disk=True,
        resolved_tabular_paths=resolved_tabular_paths,
    )
    if (
        expected != result["validation"]
        and not _matches_legacy_tabular_validation(
            result, result["validation"], expected
        )
        and not _matches_legacy_stored_cell_validation(
            result, result["validation"], expected
        )
    ):
        raise ValueError("result validation mismatch")
    if verify_disk:
        disk_report = verify_tabular_sources_on_disk(
            result, resolved_tabular_paths=resolved_tabular_paths
        )
        if not disk_report["ok"]:
            raise ProcessingError("tabular_source_verification_failed", disk_report)


def _revision_target(revision: dict) -> str:
    targets = [
        key for key in ("record_id", "claim_index", "issue_index") if key in revision
    ]
    if len(targets) != 1:
        raise ValueError("revision must identify exactly one record, claim or issue")
    return targets[0]


def _revision_authority(revision: dict) -> str:
    # Historical revisions came from the explicit human-review interface.
    authority = revision.get("authority", "human")
    if (
        authority not in ("human", "assistant")
        or type(revision.get("confirm")) is not bool
        or (authority == "assistant" and revision["confirm"])
    ):
        raise ValueError("only an explicit human revision can confirm a result")
    return authority


def _review_validation(
    result: dict,
    *,
    authoritative_disk: bool = True,
    resolved_tabular_paths: dict | None = None,
) -> dict:
    checked = check_response(
        result["response"],
        result["task"],
        result["package"],
        comparison=result["comparison"],
        authoritative_disk=authoritative_disk,
        resolved_tabular_paths=resolved_tabular_paths,
    )
    for revision in result["history"]:
        if not all(
            revision.get(k) for k in ("author", "at", "reason", "parent_result_id")
        ):
            raise ValueError("invalid revision history")
        target = _revision_target(revision)
        authority = _revision_authority(revision)
        if target == "issue_index":
            index = revision["issue_index"]
            if (
                type(index) is not int
                or not 0 <= index < len(result["response"]["issues"])
                or revision["confirm"]
            ):
                raise ValueError(
                    "issue revision requires an existing index and confirm=false"
                )
            # Diagnoses are editable notes, not scientific claims to confirm.
            continue
        if target == "claim_index":
            index = revision["claim_index"]
            if type(index) is not int or not 0 <= index < len(
                result["response"]["claims"]
            ):
                raise ValueError("revision references a missing claim")
            checked.setdefault("claim_states", {})[str(index)] = (
                "human_confirmed" if revision["confirm"] else "review_required"
            )
            continue
        key = revision["record_id"]
        if key not in checked["record_states"]:
            raise ValueError("revision references a missing record")
        if revision["confirm"]:
            checked["record_states"][key] = "human_confirmed"
        else:
            state = check_response(
                result["response"],
                result["task"],
                result["package"],
                comparison=result["comparison"],
                authoritative_disk=authoritative_disk,
                resolved_tabular_paths=resolved_tabular_paths,
            )["record_states"][key]
            checked["record_states"][key] = (
                "review_required"
                if authority == "assistant" and state == "source_located"
                else state
            )
    _check_source_resolution(result, checked)
    return checked


def _check_source_resolution(result: dict, checked: dict) -> None:
    """Replay reversible link changes before reviews; never confirm their support."""
    proof = result.get("citation_source_resolution")
    if proof is None:
        return
    if proof.get("version") not in (1, 2) or not proof.get("changes"):
        raise ValueError("invalid citation source resolution")
    base = deepcopy(result["response"])
    # Revisions replace existing rows/claims/issues. Undo them only to verify
    # the original local transformation; final scientific content stays intact.
    for revision in reversed(result["history"]):
        target = _revision_target(revision)
        if target == "record_id":
            items = base["records"]
            index = next(i for i, r in enumerate(items) if r["id"] == revision[target])
        else:
            items = base["claims" if target == "claim_index" else "issues"]
            index = revision[target]
        items[index] = deepcopy(revision["before"])
    original = deepcopy(base)
    for change in proof["changes"]:
        parent = original
        for part in change["path"][:-1]:
            parent = parent[part]
        key = change["path"][-1]
        if parent[key] != change["after"]:
            raise ValueError("citation source resolution does not match response")
        parent[key] = deepcopy(change["before"])
    adjusted, changes = resolve_citation_source_ids(
        original, result["package"], version=proof["version"]
    )
    if adjusted != base or changes != proof["changes"]:
        raise ValueError("citation source resolution does not replay")
    for change in changes:
        path = change["path"]
        if path[0] == "records":
            key = base["records"][path[1]]["id"]
            if checked["record_states"][key] not in {
                "human_confirmed",
                "conflict",
                "evidence_insufficient",
            }:
                checked["record_states"][key] = "review_required"
        elif path[0] == "claims":
            states = checked.setdefault("claim_states", {})
            key = str(path[1])
            if states.get(key) != "human_confirmed":
                states[key] = "review_required"
        for citation in checked["citations"]:
            if all(citation[k] == v for k, v in change["after"].items()):
                citation["reading"] = (
                    "source-location-unverified"
                    if change["reason"] == "same_source_unique_literal_quote_location"
                    else "source-identity-unverified"
                )


def revise_result(
    result: dict,
    revision: dict,
    *,
    resolved_tabular_paths: dict | None = None,
) -> dict:
    """An explicit revision creates a child artifact, never modifies its parent."""
    verify_result(result, resolved_tabular_paths=resolved_tabular_paths)
    target = _revision_target(revision)
    required = {target, "replacement", "author", "at", "reason", "confirm"}
    if (
        not required <= revision.keys()
        or revision.keys() - (required | {"authority"})
        or any(
            not isinstance(revision[k], str) or not revision[k].strip()
            for k in ("author", "at", "reason")
        )
        or type(revision["confirm"]) is not bool
        or not isinstance(revision["replacement"], dict)
    ):
        raise ValueError(
            "revision requires record_id, claim_index or issue_index, replacement, author, at, reason and confirm"
        )
    authority = _revision_authority(revision)
    if target == "issue_index" and revision["confirm"]:
        raise ValueError("issue revisions require confirm=false")
    updated = deepcopy(result)
    if target in {"claim_index", "issue_index"}:
        items = updated["response"]["claims" if target == "claim_index" else "issues"]
        index = revision[target]
        if type(index) is not int or not 0 <= index < len(items):
            raise ValueError("revision must identify an existing claim or issue")
    else:
        items = updated["response"].get("records", [])
        index = next(
            (i for i, r in enumerate(items) if r["id"] == revision["record_id"]), None
        )
        if index is None or revision["replacement"].get("id") != revision["record_id"]:
            raise ValueError("revision must identify an existing record")
    before = deepcopy(items[index])
    items[index] = deepcopy(revision["replacement"])
    updated["history"].append(
        {
            **deepcopy(revision),
            "authority": authority,
            "before": before,
            "parent_result_id": result["artifact_id"],
        }
    )
    # Replay explicit reviews and re-verify tabular citations against live disk originals
    # so a stale tabular-cell-located is never carried into v2 as valid.
    updated["validation"] = _review_validation(
        updated,
        authoritative_disk=True,
        resolved_tabular_paths=resolved_tabular_paths,
    )
    return seal_result(updated)


def _text(value: object) -> str:
    if value is None:
        return "未报告 / 待核对"
    if isinstance(value, list):
        return "; ".join(map(str, value))
    return str(value)


def _md(value: object) -> str:
    # Evidence/model prose is literal text. Only the exporter creates active
    # links, so a paper or model cannot embed remote images in a local report.
    text = _text(value).replace("\\", "\\\\")
    for character in "`*_[]()!#|~":
        text = text.replace(character, "\\" + character)
    return html.escape(text).replace("\n", "<br>")


def _csv(value: object) -> str:
    text = _text(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def _find_validated_citation(
    citation: dict, validated_citations: list[dict]
) -> dict | None:
    for item in validated_citations:
        if all(item.get(k) == v for k, v in citation.items()):
            return item
    return None


def _enrich_export_citation(citation: dict, validated_citations: list[dict]) -> dict:
    validated = _find_validated_citation(citation, validated_citations)
    if validated is None or validated.get("source_kind") != "tabular_cell":
        return citation
    enriched = dict(citation)
    for key in (
        "source_kind",
        "locator_kind",
        "parent_paper_id",
        "attachment_id",
        "attachment_filename",
        "attachment_sha256",
        "receipt_sha256",
        "sheet",
        "cell",
        "cell_ref",
        "literal_value",
        "formula",
        "cached_value",
        "cache_state",
        "value_kind",
        "unit",
        "table_notice",
        "reading",
        "support",
        "scientific_support",
    ):
        if key in validated:
            enriched[key] = validated[key]
    return enriched


def export_results(
    results: list[dict], task: dict, output: Path, *, sources: dict | None = None
) -> list[str]:
    formats = export_formats(task)
    sources = sources or {}
    identities = {}
    tabular_paths: dict[tuple[str, str], str] = {}
    for result in results:
        verify_result(result)
        for document in result["package"]["documents"]:
            sid = document["id"]
            identity = document["source"]["pdf_sha256"]
            if sid in identities and identities[sid] != identity:
                raise ValueError("same source ID refers to incompatible PDF versions")
            identities[sid] = identity
            pdf = document.get("locators", {}).get("pdf")
            if pdf:
                sources.setdefault(document["id"], pdf)
            for ts in _document_tabular_sources(document):
                tpath = ts.get("path")
                tsha = str(ts.get("attachment_sha256") or "").casefold()
                if tpath and tsha:
                    tabular_paths.setdefault((sid, tsha), str(tpath))
    valid_links = {}
    for sid, pdf in sources.items():
        try:
            if sha256_file(Path(pdf)) == identities.get(sid):
                valid_links[sid] = pdf
        except OSError:
            pass
    valid_tabular_links: dict[tuple[str, str], str] = {}
    for result in results:
        for document in result["package"]["documents"]:
            sid = document["id"]
            parent_pdf_sha = (document.get("source") or {}).get("pdf_sha256")
            for ts in _document_tabular_sources(document):
                tpath = ts.get("path")
                tsha = str(ts.get("attachment_sha256") or "").casefold()
                if not tpath or not tsha or (sid, tsha) in valid_tabular_links:
                    continue
                ok_disk, _, _, _ = _read_authoritative_tabular_disk(
                    ts, parent_pdf_sha256=parent_pdf_sha
                )
                if ok_disk:
                    valid_tabular_links[(sid, tsha)] = str(tpath)
    field_ids = [f["id"] for f in task["fields"]]
    lines = [
        "# 文献整理结果",
        "",
        _md(task["objective"]),
        "",
        "结果为 AI 派生资料；引用定位不等于科学支持已核实。未报告仅指所提供材料范围。",
        "",
    ]
    # Offline exports may combine compatible tasks with different document sets.
    # A missing source can also mean a deliberately selected subset, not failure.
    expected_sources = {
        d["id"]
        for source_task in [task, *(r["task"] for r in results)]
        for d in source_task["documents"]
    }
    missing_sources = expected_sources - identities.keys()
    if missing_sources:
        lines.extend(
            [
                f"本报告的派生结果涉及 {len(expected_sources & identities.keys())}/{len(expected_sources)} 份任务文献材料（含 SI，如有）。",
                "",
                "本次未包含："
                + "、".join(_md(s) for s in sorted(missing_sources))
                + "。",
                "可能因处理失败或仅选择部分结果导出；不表示原文未报告所需信息。已包含的材料也不代表字段已完整提取或科学内容已核实。",
                "",
            ]
        )
    csv_stream = io.StringIO(newline="")
    writer = csv.writer(csv_stream)
    writer.writerow(
        ["record_id", "subject", "stage"]
        + [
            f"{fid}.{key}"
            for fid in field_ids
            for key in ("value", "raw_value", "unit", "status", "context")
        ]
        + ["result_id", "sources"]
        + [f"{fid}.step_ids" for fid in field_ids]
        + ["steps"]
    )
    jsonl = []
    claim_jsonl = []
    claim_csv_stream = io.StringIO(newline="")
    claim_writer = csv.writer(claim_csv_stream)
    claim_writer.writerow(
        ["claim_index", "text", "nature", "state", "result_id", "sources"]
    )
    reference_numbers = {}
    references: list[dict] = []

    def refs(citations: list, validated_citations: list[dict]) -> str:
        numbers = []
        for citation in citations:
            enriched = _enrich_export_citation(citation, validated_citations)
            key = digest(enriched)
            if key not in reference_numbers:
                reference_numbers[key] = len(references) + 1
                references.append(enriched)
            numbers.append(f"[{reference_numbers[key]}]")
        return " ".join(numbers)

    for result in results:
        verify_result(result)
        stored_validation = result["validation"]
        live_validation = _review_validation(result, authoritative_disk=True)
        stored_cits = list(stored_validation.get("citations", []))
        live_cits = list(live_validation.get("citations", []))
        validated_citations = []
        had_live_tabular_downgrade = False
        for s_cit, l_cit in zip(stored_cits, live_cits):
            if (
                isinstance(s_cit, dict)
                and isinstance(l_cit, dict)
                and s_cit.get("source_kind") == "tabular_cell"
                and l_cit.get("source_kind") == "tabular_cell"
                and (
                    l_cit.get("reading") != s_cit.get("reading")
                    or l_cit.get("literal_value") != s_cit.get("literal_value")
                )
            ):
                validated_citations.append(l_cit)
                had_live_tabular_downgrade = True
            else:
                validated_citations.append(s_cit)
        if len(stored_cits) != len(live_cits):
            validated_citations = stored_cits
        effective_record_states = (
            dict(live_validation.get("record_states") or {})
            if had_live_tabular_downgrade
            else dict(stored_validation.get("record_states") or {})
        )
        effective_claim_states = (
            dict(live_validation.get("claim_states") or {})
            if had_live_tabular_downgrade
            else dict(stored_validation.get("claim_states") or {})
        )
        source_docs = []
        for d in result["package"]["documents"]:
            doc_entry = {
                "id": d["id"],
                "source": d["source"],
                "parsed_artifact_id": d["parsed_artifact_id"],
            }
            tab_srcs = _document_tabular_sources(d)
            if tab_srcs:
                doc_entry["tabular_sources"] = [
                    {
                        "attachment_id": ts.get("attachment_id"),
                        "attachment_filename": ts.get("attachment_filename"),
                        "attachment_sha256": ts.get("attachment_sha256"),
                        "receipt_sha256": ts.get("receipt_sha256"),
                        "paper_id": ts.get("paper_id"),
                        "sheets": [s.get("sheet") for s in ts.get("sheets", [])],
                    }
                    for ts in tab_srcs
                ]
            if d.get("table_notices"):
                doc_entry["table_notices"] = d["table_notices"]
            source_docs.append(doc_entry)
        provenance = {
            "result_id": result["artifact_id"],
            "package_id": result["package"].get("artifact_id"),
            "provider": result["provider"],
            "scientific_support": result["validation"].get(
                "scientific_support", "not-verified"
            ),
            "source_documents": source_docs,
        }
        unresolved_issues = result["validation"].get("unresolved_issue_locations", {})
        if unresolved_issues:
            provenance["unresolved_issues"] = [
                {
                    "issue_index": int(index),
                    "issue": result["response"]["issues"][int(index)],
                    "location_validation": location,
                }
                for index, location in unresolved_issues.items()
            ]
        if result.get("citation_source_resolution"):
            proof = result["citation_source_resolution"]
            provenance["citation_source_resolution"] = proof
            lines.extend(
                [
                    (
                        f"来源位置已按同源唯一原句纠正 {len(proof['changes'])} 处，仍待核对；原引用与变更保存在结果 JSON 中。"
                        if proof["version"] == 2
                        else f"来源标识已按同页、同块原句纠正 {len(proof['changes'])} 处，仍待核对；原引用与变更保存在结果 JSON 中。"
                    ),
                    "",
                ]
            )
        for record in result["response"].get("records", []):
            lines.extend(
                [
                    f"## {_md(record['subject'])} · {_md(record['stage'])}",
                    "",
                    "| 字段 | 值 | 单位 | 原始读法 | 性质 / 状态 / 来源 |",
                    "| --- | --- | --- | --- | --- |",
                ]
            )
            row = [record["id"], record["subject"], record["stage"]]
            record_citations = []
            record_provenance = []
            step_orders = {step["id"]: step["order"] for step in record["steps"]}
            for definition in task["fields"]:
                field = record["fields"][definition["id"]]
                references_text = refs(field["citations"], validated_citations)
                value_text = _md(field["value"])
                if field["context"]:
                    value_text += "<br>说明：" + _md(field["context"])
                if field["step_ids"]:
                    value_text += "<br>关联本记录步骤：" + "、".join(
                        str(step_orders[sid]) for sid in field["step_ids"]
                    )
                mismatch_notes = []
                for cit in field["citations"]:
                    matched_val = _find_validated_citation(cit, validated_citations)
                    if (
                        matched_val is not None
                        and matched_val.get("source_kind") == "tabular_cell"
                        and matched_val.get("reading")
                        in {"tabular-cell-mismatch", "tabular-value-mismatch"}
                    ):
                        real_lit = matched_val.get("literal_value")
                        coord = matched_val.get("cell_ref") or "-"
                        mismatch_notes.append(
                            f"表格定位待核对（{matched_val['reading']}；原表 {_md(coord)}={_md(real_lit if real_lit is not None else 'null')}）"
                        )
                if mismatch_notes:
                    value_text += "<br>" + "；".join(dict.fromkeys(mismatch_notes))
                lines.append(
                    f"| {_md(definition.get('label', definition['id']))} | {value_text} | {_md(field['unit'] or '')} | {_md(field['raw_value'] or ('见引用' if field['value'] is not None else None))} | {NATURE_LABELS[field['nature']]} / {FIELD_STATUS[field['status']]} {references_text} |"
                )
                row.extend(
                    [
                        field[k]
                        for k in ("value", "raw_value", "unit", "status", "context")
                    ]
                )
                for cit in field["citations"]:
                    record_citations.append(
                        _enrich_export_citation(cit, validated_citations)
                    )
                    matched_val = _find_validated_citation(cit, validated_citations)
                    if matched_val is not None:
                        record_provenance.append(matched_val)
            for step in record["steps"]:
                for cit in step["citations"]:
                    matched_val = _find_validated_citation(cit, validated_citations)
                    if matched_val is not None:
                        record_provenance.append(matched_val)
            writer.writerow(
                [_csv(v) for v in row]
                + [
                    result["artifact_id"],
                    _csv(json.dumps(record_citations, ensure_ascii=False)),
                ]
                + [
                    json.dumps(record["fields"][fid]["step_ids"], ensure_ascii=False)
                    for fid in field_ids
                ]
                + [json.dumps(record["steps"], ensure_ascii=False)]
            )
            lines.append("")
            for step in record["steps"]:
                lines.append(
                    f"{step['order']}. {_md(step['description'])} ({NATURE_LABELS[step['nature']]}) {refs(step['citations'], validated_citations)}"
                )
            lines.append("")
            jsonl.append(
                json.dumps(
                    {
                        "schema": "aletheia-nexus/research-record/v1",
                        **record,
                        **provenance,
                        "citation_provenance": record_provenance,
                        "state": effective_record_states[record["id"]],
                    },
                    ensure_ascii=False,
                )
            )
        for index, claim in enumerate(result["response"]["claims"]):
            claim_state = effective_claim_states.get(str(index), "review_required")
            enriched_claim_cits = [
                _enrich_export_citation(c, validated_citations)
                for c in claim["citations"]
            ]
            claim_provenance = [
                v
                for c in claim["citations"]
                if (v := _find_validated_citation(c, validated_citations)) is not None
            ]
            claim_writer.writerow(
                [
                    index,
                    _csv(claim["text"]),
                    claim["nature"],
                    claim_state,
                    result["artifact_id"],
                    _csv(json.dumps(enriched_claim_cits, ensure_ascii=False)),
                ]
            )
            claim_jsonl.append(
                json.dumps(
                    {
                        "schema": "aletheia-nexus/research-claim/v1",
                        "claim_index": index,
                        **claim,
                        **provenance,
                        "citation_provenance": claim_provenance,
                        "state": claim_state,
                    },
                    ensure_ascii=False,
                )
            )
            lines.extend(
                [
                    f"- {_md(claim['text'])} ({NATURE_LABELS[claim['nature']]}) {refs(claim['citations'], validated_citations)}",
                    "",
                ]
            )
        material_requests = [
            request
            for request in result["response"].get("requests", [])
            if not request["pages"]
        ]
        if material_requests:
            lines.extend(["**待补充材料**", ""])
            for request in material_requests:
                lines.extend(
                    [f"- {_md(request['source_id'])}：{_md(request['reason'])}", ""]
                )
        issues = result["response"]["issues"]
        if issues:
            lines.extend(
                [f"<details><summary>待核对事项（{len(issues)}）</summary>", ""]
            )
            for index, issue in enumerate(issues):
                detail = _md(issue["detail"])
                if str(index) in unresolved_issues:
                    detail += (
                        "<br>提示位置未定位，待核对：原报 "
                        + _md(issue["source_id"])
                        + "，PDF 页码 "
                        + _md(issue["page"])
                        + "；保留原提示，未生成原文链接。"
                    )
                lines.extend([f"- {detail}", ""])
            lines.extend(["</details>", ""])
    if references:
        lines.extend(["## 原文入口", ""])
    for number, citation in enumerate(references, 1):
        sid = citation["source_id"]
        if citation.get("source_kind") == "tabular_cell":
            att_name = citation.get("attachment_filename") or "SI"
            coord_label = (
                citation.get("cell_ref")
                or f"{citation.get('sheet') or '?'}!{citation.get('cell') or '?'}"
            )
            label = f"{sid} SI {att_name} · {coord_label}"
            att_sha = str(citation.get("attachment_sha256") or "").casefold()
            if (sid, att_sha) in valid_tabular_links:
                link = f"[{label}]({Path(valid_tabular_links[(sid, att_sha)]).resolve().as_uri()})"
            else:
                link = label + "（本地附件不可用或哈希不匹配；请按结果中的哈希定位）"
            lit = citation.get("literal_value")
            meta_parts = [
                f"attachment_id={_md(citation.get('attachment_id') or '-')}",
                f"attachment_sha256={_md(att_sha or '-')}",
                f"sheet={_md(citation.get('sheet') or '-')}",
                f"cell={_md(citation.get('cell') or '-')}",
                f"literal_value={_md(lit if lit is not None else 'null')}",
                f"reading={_md(citation.get('reading') or 'tabular-cell-unverified')}",
                f"scientific_support={_md(citation.get('scientific_support') or 'not-verified')}",
            ]
            if citation.get("formula"):
                meta_parts.append(f"formula={_md(citation['formula'])}")
            reading_val = str(citation.get("reading") or "tabular-cell-unverified")
            mismatch_suffix = (
                f"；待核对：引用值与不可变原工作簿不一致（原表字面值={_md(lit if lit is not None else 'null')}）"
                if reading_val in {"tabular-cell-mismatch", "tabular-value-mismatch"}
                else ""
            )
            lines.append(
                f"[{number}] {link}：{_md(citation['quote'])}（{', '.join(meta_parts)}{mismatch_suffix}）"
            )
            continue
        label = f"{sid} PDF p.{citation['page']}"
        link = (
            f"[{label}]({Path(valid_links[sid]).resolve().as_uri()}#page={citation['page']})"
            if sid in valid_links
            else label + "（本地原文件不可用或已变化；请按结果中的哈希定位）"
        )
        lines.append(f"[{number}] {link}：{_md(citation['quote'])}")
    outputs = []
    for format_name, name, payload in (
        ("markdown", "report.md", "\n".join(lines) + "\n"),
        ("csv", "table.csv", "\ufeff" + csv_stream.getvalue()),
        ("jsonl", "records.jsonl", "\n".join(jsonl) + ("\n" if jsonl else "")),
    ):
        if format_name in formats:
            write_ai_export(output / name, payload)
            outputs.append(name)
    if "jsonl" in formats and claim_jsonl:
        write_ai_export(output / "claims.jsonl", "\n".join(claim_jsonl) + "\n")
        outputs.append("claims.jsonl")
    if "csv" in formats and claim_jsonl:
        write_ai_export(output / "claims.csv", "\ufeff" + claim_csv_stream.getvalue())
        outputs.append("claims.csv")
    return outputs


def export_prepared(packages: list[dict], task: dict, output: Path) -> None:
    """Readable local material; no empty AI report pretending extraction occurred."""
    lines = [
        "# 本地文献材料",
        "",
        _md(task["objective"]),
        "",
        "已准备以下原文材料；未调用远程 AI，尚未执行字段提取。",
        "",
    ]
    for package in packages:
        for document in package["documents"]:
            pdf = Path(document["locators"]["pdf"]).as_uri()
            lines.extend(
                [
                    f"## {_md(document['source']['title'] or document['id'])}",
                    "",
                    f"[打开 PDF]({pdf}) · 所选页：{document['pages_requested']}",
                    "",
                ]
            )
            for block in document["blocks"]:
                lines.extend(
                    [
                        _md(block["text"]),
                        "",
                        f"[PDF p.{block['page']}]({pdf}#page={block['page']})",
                        "",
                    ]
                )
            for note in document["notes"]:
                lines.extend(["用户备注：" + _md(note), ""])
            for correction in document["corrections"]:
                lines.extend(
                    [
                        "人工读法修订：" + _md(correction["replacement"]),
                        "依据：" + _md(correction["reason"]),
                        "",
                    ]
                )
    write_ai_export(output / "report.md", "\n".join(lines) + "\n")
