"""Task overlays and bounded page images; never rewrite source artifacts."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import struct
import subprocess
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from aletheia_nexus.content.artifact import ParsedArtifact
from aletheia_nexus.content.corpus import Corpus, CorpusDocument, search_corpus
from aletheia_nexus.content.evidence import build_evidence_pack
from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.content.query import match_score, query_terms
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.logging_utils import is_reparse_point

from .contracts import digest
from .native_table import (
    TABULAR_EVIDENCE_PREFIX,
    NativeTableLimitError,
    build_tabular_cell_index,
    format_native_table_evidence,
    make_table_notice,
    parse_tabular_evidence_note,
    read_native_delimited,
    read_native_xlsx,
    summarize_tabular_sheets,
)
from .provider import ProcessingError

PACKAGE_SCHEMA = "aletheia-nexus/task-package/v1"
BUILDER_VERSION = "5"
MODEL_PROJECTION_VERSION = "2"


def _model_warnings(document: dict) -> list[dict]:
    """Summarize repeated diagnostics without merging different readings."""
    grouped = {}
    for warning in document.get("warnings", []):
        page = warning.get("page")
        if page is not None and page not in document["pages_requested"]:
            continue
        detail = " ".join((warning.get("detail") or "").split())
        # Some parser diagnostics repeat the separately recorded page in prose.
        # Do not generalize other numbers: they may describe different failures.
        if page is not None:
            detail = detail.removeprefix(f"page {page}: ")
        key = (warning.get("code"), detail)
        item = grouped.setdefault(
            key, {"code": key[0], "detail": detail, "pages": [], "count": 0}
        )
        if page not in item["pages"]:
            item["pages"].append(page)
        item["count"] += 1
    return list(grouped.values())


def _model_figures(document: dict) -> list[dict]:
    """Retain existing figure links and expose adjacent text as context only."""
    blocks = document["blocks"]
    by_id = {block["id"]: block for block in blocks}
    pages = {page["page"]: page for page in document.get("pages", [])}
    figures = []
    for figure in document.get("figures", []):
        item = {
            key: figure.get(key)
            for key in (
                "id",
                "caption",
                "caption_block_id",
                "interpretation_status",
                "association",
            )
        }
        linked_ids = set(figure.get("object_block_ids", []))
        regions = []
        for obj in figure.get("source_objects", []):
            linked_ids.update(obj.get("annotation_block_ids", []))
            regions.append(
                {
                    "page": obj["page"],
                    "bbox": obj.get("bbox"),
                    "coordinate_system": pages.get(obj["page"], {}).get(
                        "coordinate_system"
                    ),
                }
            )
        linked_ids.update(
            block["id"] for block in blocks if block.get("object_ref") == figure["id"]
        )
        item["linked_block_ids"] = [b["id"] for b in blocks if b["id"] in linked_ids]
        item["source_regions"] = regions
        item["adjacent_block_ids"] = []
        caption = by_id.get(figure.get("caption_block_id"))
        if caption is not None:
            evidence = caption.get("evidence", {})
            item["caption_location"] = {
                "page": caption["page"],
                "bbox": evidence.get("bbox"),
                "coordinate_system": evidence.get("coordinate_system"),
            }
            index = blocks.index(caption)
            item["adjacent_block_ids"] = [
                blocks[i]["id"]
                for i in (index - 1, index + 1)
                if 0 <= i < len(blocks) and blocks[i]["page"] == caption["page"]
            ]
        item["pages"] = sorted(
            {region["page"] for region in regions}
            | {by_id[bid]["page"] for bid in item["linked_block_ids"]}
            | ({caption["page"]} if caption is not None else set())
        )
        figures.append(item)
    return figures


def model_material(package: dict) -> dict:
    """Keep readings and table relationships; retain detailed geometry locally.

    The full package remains the audit artifact. Repeating anchors, diagnostics and
    alternative texts in multiple views needlessly consumes the model's context.
    """
    documents = []
    for document in package["documents"]:
        source = document["source"]
        projected_doc = {
            "id": document["id"],
            "source": {
                key: source.get(key)
                for key in ("title", "doi", "document_role", "page_count", "parent")
            },
            "pages_requested": document["pages_requested"],
            "omitted_pages": document["omitted_pages"],
            "image_pages": sorted(
                {
                    image["page"]
                    for image in package["images"]
                    if image["source_id"] == document["id"]
                }
            ),
            "blocks": [
                {
                    key: block.get(key)
                    for key in (
                        "id",
                        "page",
                        "text",
                        "kind",
                        "uncertain",
                        "content_region",
                    )
                }
                for block in document["blocks"]
            ],
            "tables": document.get("tables", []),
            "figures": _model_figures(document),
            "warnings": _model_warnings(document),
            "notes": document["notes"],
            "corrections": document["corrections"],
        }
        if document.get("table_notices"):
            projected_doc["table_notices"] = [
                {
                    key: notice.get(key)
                    for key in (
                        "attachment_id",
                        "attachment_sha256",
                        "filename",
                        "reason",
                        "available_sheets",
                        "detail",
                    )
                    if notice.get(key) is not None
                }
                for notice in document["table_notices"]
            ]
        documents.append(projected_doc)
    reading_guidance = [
        "Parser warnings and not-interpreted describe unverified automated "
        "transcription, not an inability to read supplied images. Inspect the "
        "actual page images listed in each document's image_pages for relevant "
        "figure values, symbols and relationships. Image availability alone "
        "does not establish legibility or scientific correctness.",
        "Figure linked_block_ids and source_regions retain parser associations. "
        "Adjacent_block_ids are same-page reading-order context, which may "
        "include caption continuations or unrelated text; verify the relation "
        "rather than treating adjacency as a confirmed caption extension.",
        "Warnings are grouped by code and detail with affected pages and "
        "occurrence counts; full diagnostics remain in the local package.",
    ]
    has_tabular = any(
        isinstance(note, str) and note.startswith(TABULAR_EVIDENCE_PREFIX)
        for doc in documents
        for note in doc.get("notes", [])
    ) or any(
        bool(doc.get("tabular_sources")) or bool(doc.get("table_notices"))
        for doc in package["documents"]
    )
    if has_tabular:
        reading_guidance.append(
            "Tabular SI coordinate notes preserve exact sheet!cell coordinates and raw "
            "source literals without formula recalculation or unit conversion; cite the "
            "parent source_id (page 1, block_id null) alongside the exact sheet!cell "
            "coordinate and literal (or attachment_stem!sheet!cell=literal)."
        )
    return {
        "projection_version": MODEL_PROJECTION_VERSION,
        "reading_guidance": reading_guidance,
        "artifact_id": package.get("artifact_id"),
        "parent_id": package.get("parent_id"),
        "mode": package.get("mode"),
        "documents": documents,
        "images": package["images"],
    }


def _check_tabular_path_safe(path: Path) -> Path:
    current = path
    while True:
        if is_reparse_point(current):
            raise ProcessingError("source_changed")
        if current.parent == current:
            break
        current = current.parent
    return path.resolve()


def extract_supplied_tabular_cell_index(raw_ts: dict) -> dict[str, dict]:
    """Extract caller-supplied cell mappings from a tabular_source dict for validation."""
    supplied: dict[str, dict] = {}
    if isinstance(raw_ts.get("cell_index"), dict):
        for cref, cell in raw_ts["cell_index"].items():
            if isinstance(cell, dict):
                supplied[str(cell.get("cell_ref") or cref)] = deepcopy(cell)
    elif raw_ts.get("cells"):
        for cell in raw_ts["cells"]:
            if isinstance(cell, dict):
                cref = str(cell.get("cell_ref") or f"{cell['sheet']}!{cell['cell']}")
                supplied[cref] = deepcopy(cell)
    elif raw_ts.get("sheets") and any(
        isinstance(s, dict) and ("rows" in s or "cells" in s) for s in raw_ts["sheets"]
    ):
        if any(isinstance(s, dict) and "rows" in s for s in raw_ts["sheets"]):
            supplied = build_tabular_cell_index({"sheets": raw_ts["sheets"]})
        else:
            for sheet in raw_ts["sheets"]:
                if not isinstance(sheet, dict):
                    continue
                sname = str(sheet.get("sheet") or "")
                for cell in sheet.get("cells", []):
                    if isinstance(cell, dict):
                        cref = str(cell.get("cell_ref") or f"{sname}!{cell['cell']}")
                        supplied[cref] = {
                            "sheet": sname,
                            **deepcopy(cell),
                            "cell_ref": cref,
                        }
    return supplied


def tabular_cells_discrepancies(
    supplied_cells: dict[str, dict], authoritative_cells: dict[str, dict]
) -> list[dict]:
    """Return discrepancies between caller-supplied cells and verified disk cells."""
    diffs: list[dict] = []
    for cref, scell in supplied_cells.items():
        acell = authoritative_cells.get(cref)
        if acell is None:
            diffs.append({"cell_ref": cref, "reason": "unknown_cell"})
            continue
        if "literal" in scell and scell["literal"] != acell.get("literal"):
            diffs.append(
                {
                    "cell_ref": cref,
                    "field": "literal",
                    "supplied": scell["literal"],
                    "actual": acell.get("literal"),
                }
            )
            continue
        if "literal_value" in scell and scell["literal_value"] != acell.get(
            "literal_value"
        ):
            diffs.append(
                {
                    "cell_ref": cref,
                    "field": "literal_value",
                    "supplied": scell["literal_value"],
                    "actual": acell.get("literal_value"),
                }
            )
            continue
        for field_name in ("formula", "cached_value", "cache_state", "is_blank"):
            if field_name in scell and scell[field_name] != acell.get(field_name):
                diffs.append(
                    {
                        "cell_ref": cref,
                        "field": field_name,
                        "supplied": scell[field_name],
                        "actual": acell.get(field_name),
                    }
                )
                break
    return diffs


def _verify_tabular_source_files(
    entry: dict, *, parent_identity: dict | None = None
) -> None:
    raw_path = entry.get("path")
    expected_sha = str(entry.get("attachment_sha256") or "").casefold()
    if raw_path:
        att_path = _check_tabular_path_safe(Path(raw_path))
        if not att_path.is_file():
            raise ProcessingError("source_changed")
        if expected_sha and sha256_file(att_path) != expected_sha:
            raise ProcessingError("source_changed")
    raw_receipt = entry.get("receipt_path")
    expected_receipt_sha = str(entry.get("receipt_sha256") or "").casefold()
    if raw_receipt:
        receipt_path = _check_tabular_path_safe(Path(raw_receipt))
        if not receipt_path.is_file():
            raise ProcessingError("source_changed")
        receipt_bytes = receipt_path.read_bytes()
        if (
            expected_receipt_sha
            and hashlib.sha256(receipt_bytes).hexdigest() != expected_receipt_sha
        ):
            raise ProcessingError("source_changed")
        try:
            rec = json.loads(receipt_bytes.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError):
            raise ProcessingError("source_changed") from None
        if not isinstance(rec, dict):
            raise ProcessingError("source_changed")
        rec_item_sha = str(rec.get("sha256") or "").casefold()
        if expected_sha and rec_item_sha and rec_item_sha != expected_sha:
            raise ProcessingError("tabular_source_parent_mismatch")
        if parent_identity is not None:
            schema = rec.get("schema")
            if schema in {
                "aletheia-nexus/local-attachment/v1",
                "aletheia-nexus/attachment-source/v1",
            }:
                parent = rec.get("parent")
                parent_pdf_sha = str(parent_identity.get("pdf_sha256") or "").casefold()
                if (
                    not isinstance(parent, dict)
                    or str(parent.get("pdf_sha256") or "").casefold() != parent_pdf_sha
                    or (
                        parent.get("article_id") is not None
                        and parent_identity.get("article_id") is not None
                        and parent.get("article_id") != parent_identity["article_id"]
                    )
                ):
                    raise ProcessingError("tabular_source_parent_mismatch")
            elif schema == "aletheia-nexus/standalone-attachment-source/v1":
                if rec.get("association_status") != "DOI_ONLY":
                    raise ProcessingError("tabular_source_parent_mismatch")
                parent_doi = parent_identity.get("doi")
                rec_doi = rec.get("doi")
                if (
                    parent_doi
                    and rec_doi
                    and normalize_doi(rec_doi) != normalize_doi(parent_doi)
                ):
                    raise ProcessingError("tabular_source_parent_mismatch")


def _normalize_tabular_source(
    raw_ts: dict,
    *,
    source_id: str,
    base: Path,
    paper_id: str | None = None,
    parent_identity: dict | None = None,
    _out_auth_note: list[str] | None = None,
) -> dict:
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
    receipt_sha = raw_ts.get("receipt_sha256")
    receipt_sha_norm = str(receipt_sha).casefold() if receipt_sha else None

    raw_path = raw_ts.get("path")
    resolved_path: str | None = None
    if raw_path:
        cand = Path(raw_path)
        if not cand.is_absolute():
            cand = base / cand
        resolved_path = str(_check_tabular_path_safe(cand))
        if not att_filename:
            att_filename = Path(resolved_path).name

    raw_receipt = raw_ts.get("receipt_path")
    resolved_receipt: str | None = None
    if raw_receipt:
        rcand = Path(raw_receipt)
        if not rcand.is_absolute():
            rcand = base / rcand
        resolved_receipt = str(_check_tabular_path_safe(rcand))

    entry: dict = {
        "paper_id": raw_ts.get("paper_id") or paper_id or source_id,
        "source_id": raw_ts.get("source_id") or source_id,
        "attachment_id": att_id,
        "attachment_filename": att_filename,
        "attachment_sha256": att_sha,
        "receipt_sha256": receipt_sha_norm,
        "path": resolved_path,
        "receipt_path": resolved_receipt,
        "role": str(raw_ts.get("role") or "SUPPLEMENT"),
        "source_format": raw_ts.get("source_format")
        or (Path(att_filename).suffix.lower().lstrip(".") if att_filename else None),
        "sheets": deepcopy(list(raw_ts.get("sheets") or [])),
        "unselected_sheets": deepcopy(list(raw_ts.get("unselected_sheets") or [])),
        "table_notices": deepcopy(list(raw_ts.get("table_notices") or [])),
        "warnings": list(raw_ts.get("warnings") or []),
    }
    for flag in ("integrity_error", "sha256_mismatch", "missing"):
        if raw_ts.get(flag) is not None:
            entry[flag] = raw_ts[flag]
    _verify_tabular_source_files(entry, parent_identity=parent_identity)

    supplied_cell_index = extract_supplied_tabular_cell_index(raw_ts)
    cell_index: dict[str, dict] = {}

    if resolved_path:
        att_path = Path(resolved_path)
        suffix = att_path.suffix.lower()
        selected_sheets: list[str] | None = None
        if (
            suffix == ".xlsx"
            and entry["unselected_sheets"]
            and entry["sheets"]
            and all(isinstance(s, dict) and s.get("sheet") for s in entry["sheets"])
        ):
            selected_sheets = [str(s["sheet"]) for s in entry["sheets"]]
        try:
            view = (
                read_native_xlsx(att_path, sheets=selected_sheets)
                if suffix == ".xlsx"
                else read_native_delimited(att_path)
            )
            if att_sha and view.get("source_workbook_sha256") != att_sha:
                raise ProcessingError("source_changed")
            auth_cell_index = build_tabular_cell_index(view)
            auth_sheets = summarize_tabular_sheets(view)
            if supplied_cell_index:
                diffs = tabular_cells_discrepancies(
                    supplied_cell_index, auth_cell_index
                )
                if diffs:
                    raise ProcessingError(
                        "tabular_source_content_mismatch",
                        {"attachment_id": att_id, "discrepancies": diffs[:5]},
                    )
            if entry["sheets"]:
                auth_by_name = {s["sheet"]: s for s in auth_sheets}
                for raw_sheet in entry["sheets"]:
                    if not isinstance(raw_sheet, dict) or not raw_sheet.get("sheet"):
                        continue
                    sname = str(raw_sheet["sheet"])
                    if sname not in auth_by_name:
                        raise ProcessingError(
                            "tabular_source_content_mismatch",
                            {"attachment_id": att_id, "unknown_sheet": sname},
                        )
                    if (
                        raw_sheet.get("source_part_sha256")
                        and auth_by_name[sname].get("source_part_sha256")
                        and raw_sheet["source_part_sha256"]
                        != auth_by_name[sname]["source_part_sha256"]
                    ):
                        raise ProcessingError(
                            "tabular_source_content_mismatch",
                            {"attachment_id": att_id, "sheet": sname},
                        )
            entry["sheets"] = auth_sheets
            entry["unselected_sheets"] = list(view.get("unselected_sheets") or [])
            entry["warnings"] = list(view.get("warnings") or [])
            entry["populated_cells"] = int(
                view.get("populated_cells") or len(auth_cell_index)
            )
            entry["source_format"] = view.get("source_format") or suffix.lstrip(".")
            cell_index = auth_cell_index
            if view.get("table_notices"):
                for notice in view["table_notices"]:
                    if notice not in entry["table_notices"]:
                        entry["table_notices"].append(deepcopy(notice))
            if _out_auth_note is not None:
                try:
                    _out_auth_note.append(
                        format_native_table_evidence(
                            view, filename=att_filename or att_path.name
                        )
                    )
                except NativeTableLimitError as exc:
                    entry["table_notices"].append(
                        make_table_notice(
                            paper_id=entry["paper_id"],
                            source_id=source_id,
                            attachment_id=att_id,
                            filename=att_filename or att_path.name,
                            attachment_sha256=att_sha or None,
                            reason=exc.reason or "max_bytes_exceeded",
                            available_sheets=exc.available_sheets,
                            detail=str(exc),
                        )
                    )
        except NativeTableLimitError as exc:
            if supplied_cell_index:
                raise ProcessingError(
                    "tabular_source_content_mismatch",
                    {"attachment_id": att_id, "reason": exc.reason or "limit_exceeded"},
                ) from None
            entry["table_notices"].append(
                make_table_notice(
                    paper_id=entry["paper_id"],
                    source_id=source_id,
                    attachment_id=att_id,
                    filename=att_filename or att_path.name,
                    attachment_sha256=att_sha or None,
                    reason=exc.reason or "max_cells_exceeded",
                    available_sheets=exc.available_sheets,
                    detail=str(exc),
                )
            )
    else:
        cell_index = supplied_cell_index

    entry["cell_index"] = cell_index
    entry["populated_cells"] = int(
        entry.get("populated_cells") or raw_ts.get("populated_cells") or len(cell_index)
    )
    return entry


def _derive_tabular_sources_from_notes(config: dict, identity: dict) -> list[dict]:
    derived: list[dict] = []
    source_id = str(config.get("id") or identity.get("article_id") or "")
    paper_id = str(config.get("paper_id") or identity.get("paper_id") or source_id)
    for idx, note in enumerate(config.get("notes", [])):
        parsed = parse_tabular_evidence_note(note)
        if parsed is None:
            continue
        sha = parsed.get("attachment_sha256") or ""
        att_id = "si_" + sha[:16] if sha else f"si_note_{idx + 1}"
        derived.append(
            {
                "paper_id": paper_id,
                "source_id": source_id,
                "attachment_id": att_id,
                "attachment_filename": parsed["attachment_filename"],
                "attachment_sha256": sha,
                "receipt_sha256": None,
                "path": None,
                "receipt_path": None,
                "role": "SUPPLEMENT",
                "source_format": Path(parsed["attachment_filename"])
                .suffix.lower()
                .lstrip(".")
                or None,
                "sheets": parsed["sheets"],
                "unselected_sheets": [],
                "cell_index": parsed["cell_index"],
                "populated_cells": parsed["populated_cells"],
                "table_notices": [],
                "warnings": [],
            }
        )
    return derived


@dataclass
class Source:
    config: dict
    pdf: Path
    sidecar: Path
    identity: dict
    artifact: ParsedArtifact | None
    tabular_sources: list[dict] = field(default_factory=list)
    authoritative_tabular_notes: dict[tuple[str, str], str] = field(
        default_factory=dict
    )

    def verify(self) -> None:
        if (
            sha256_file(self.pdf) != self.identity["pdf_sha256"]
            or sha256_file(self.sidecar) != self.identity["acquisition_sidecar_sha256"]
        ):
            raise ProcessingError("source_changed")
        if self.artifact is not None:
            current = ParsedArtifact.load(self.artifact.path)
            if current.document["artifact_id"] != self.artifact.document["artifact_id"]:
                raise ProcessingError("parsed_artifact_changed")
        for ts in self.tabular_sources:
            _verify_tabular_source_files(ts, parent_identity=self.identity)


def load_source(config: dict, base: Path, mode: str) -> Source:
    artifact = None
    if config.get("artifact") and not (mode == "direct" and config.get("pdf")):
        artifact = ParsedArtifact.load((base / config["artifact"]).resolve())
    # A freshly loaded artifact has not escaped this function. Read its validated
    # defensive snapshot once; each property access otherwise validates and
    # deep-copies the entire document for the same identity/correction checks.
    artifact_document = artifact.document if artifact else None
    existing = artifact_document["source"] if artifact_document else None
    locators = existing.get("locators", {}) if existing else {}

    def locate(key: str, locator: str) -> Path | None:
        if config.get(key):
            return (base / config[key]).resolve()
        if artifact and locators.get(locator):
            return (artifact.path.parent / locators[locator]).resolve()
        return None

    pdf = locate("pdf", "pdf")
    if pdf is None:
        raise ProcessingError("source_pdf_required")
    gated = validate_parser_input(
        pdf, sidecar_path=locate("sidecar", "acquisition_sidecar")
    )
    identity = {
        "artifact_id": "an:source:sha256:" + gated.pdf_sha256,
        "pdf_sha256": gated.pdf_sha256,
        "acquisition_sidecar_sha256": gated.sidecar_sha256,
        "doi": gated.doi,
        "title": gated.title,
        "article_id": gated.article_id,
        "page_count": gated.page_count,
        "document_role": gated.document_role,
        "identity_basis": gated.identity_basis,
        "parent": gated.parent,
    }
    if existing:
        for key in ("pdf_sha256", "acquisition_sidecar_sha256", "doi", "page_count"):
            if existing[key] != identity[key]:
                raise ProcessingError("source_identity_mismatch")
        if artifact_document["schema"].endswith("/v3") and any(
            existing.get(k) != identity[k]
            for k in (
                "document_role",
                "parent",
                "title",
                "article_id",
                "identity_basis",
            )
        ):
            raise ProcessingError("source_identity_mismatch")
    if mode != "direct" and (not artifact or artifact_document["status"] == "FAILED"):
        raise ProcessingError("parser_problem")
    for key in ("pages", "image_pages"):
        if any(p > gated.page_count for p in config.get(key, [])):
            raise ProcessingError("page_out_of_bounds")
    corrections = config.get("corrections", [])
    blocks = (
        {b["id"]: b for b in artifact_document["blocks"]} if artifact_document else {}
    )
    if len({c["block_id"] for c in corrections}) != len(corrections):
        raise ValueError("one correction per block per task revision")
    for correction in corrections:
        block = blocks.get(correction["block_id"])
        if block is None or block["text"] != correction["original"]:
            raise ValueError("correction must retain the exact original block reading")
    raw_tabular_sources = list(config.get("tabular_sources", []))
    tabular_sources: list[dict] = []
    auth_notes: dict[tuple[str, str], str] = {}
    for ts in raw_tabular_sources:
        captured: list[str] = []
        norm = _normalize_tabular_source(
            ts,
            source_id=str(config.get("id") or identity.get("article_id") or ""),
            base=base,
            paper_id=config.get("paper_id"),
            parent_identity=identity,
            _out_auth_note=captured,
        )
        tabular_sources.append(norm)
        if captured:
            auth_notes[
                (
                    str(norm.get("attachment_sha256") or "").casefold(),
                    str(norm.get("attachment_filename") or ""),
                )
            ] = captured[0]
    if raw_tabular_sources:
        for note in config.get("notes", []):
            if not isinstance(note, str) or not note.startswith(
                TABULAR_EVIDENCE_PREFIX
            ):
                continue
            parsed_note = parse_tabular_evidence_note(note)
            if parsed_note is None:
                raise ProcessingError("tabular_note_content_mismatch")
            note_sha = str(parsed_note.get("attachment_sha256") or "").casefold()
            note_fname = str(parsed_note.get("attachment_filename") or "")
            exact_key = (note_sha, note_fname)
            if exact_key in auth_notes:
                if note != auth_notes[exact_key]:
                    raise ProcessingError("tabular_note_content_mismatch")
                continue
            matching_ts = [
                t
                for t in tabular_sources
                if note_sha
                and str(t.get("attachment_sha256") or "").casefold() == note_sha
                and (
                    not note_fname
                    or not t.get("attachment_filename")
                    or t.get("attachment_filename") == note_fname
                )
            ]
            if not matching_ts:
                raise ProcessingError("tabular_note_outside_source_scope")
            if not any(
                not tabular_cells_discrepancies(
                    parsed_note["cell_index"], t.get("cell_index") or {}
                )
                for t in matching_ts
            ):
                raise ProcessingError("tabular_note_content_mismatch")
    else:
        tabular_sources = _derive_tabular_sources_from_notes(config, identity)
    return Source(
        deepcopy(config),
        pdf,
        gated.sidecar_path,
        identity,
        artifact,
        tabular_sources=tabular_sources,
        authoritative_tabular_notes=auth_notes,
    )


def render_page(
    pdf: Path,
    page: int,
    *,
    scale: int = 1600,
    crop: tuple[int, int, int, int] | None = None,
) -> bytes:
    """Render only one CropBox page at bounded dimensions; no OCR or network."""
    binary = shutil.which("pdftoppm")
    if not binary:
        raise ProcessingError("page_renderer_unavailable")
    with TemporaryDirectory(prefix="an-page-") as temporary:
        prefix = Path(temporary) / "page"
        try:
            subprocess.run(
                [
                    binary,
                    "-f",
                    str(page),
                    "-l",
                    str(page),
                    "-singlefile",
                    "-cropbox",
                    "-scale-to",
                    str(scale),
                    *(
                        [
                            "-x",
                            str(crop[0]),
                            "-y",
                            str(crop[1]),
                            "-W",
                            str(crop[2]),
                            "-H",
                            str(crop[3]),
                        ]
                        if crop
                        else []
                    ),
                    "-png",
                    str(pdf),
                    str(prefix),
                ],
                check=True,
                timeout=60,
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            data = prefix.with_suffix(".png").read_bytes()
        except (OSError, subprocess.SubprocessError):
            raise ProcessingError("page_render_failed") from None
    if len(data) > 12_000_000 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ProcessingError("page_image_budget_exceeded")
    return data


def render_page_tiles(pdf: Path, page: int) -> list[dict]:
    """Overview plus four overlapping crops in displayed CropBox coordinates.

    Use Poppler's own pixel crop, including page rotation, without a new imaging
    dependency. The overview preserves context; each crop retains small text.
    Normalized boxes have a top-left origin and refer to the displayed page.
    """
    overview = render_page(pdf, page, scale=3200)
    if len(overview) < 24 or overview[12:16] != b"IHDR":
        raise ProcessingError("invalid_page_image")
    width, height = struct.unpack(">II", overview[16:24])
    if not (1 <= width <= 3200 and 1 <= height <= 3200):
        raise ProcessingError("page_image_budget_exceeded")
    pieces = [{"bytes": overview, "region": [0, 0, 1, 1], "view": "overview"}]
    for y0, y1 in ((0, 0.55), (0.45, 1)):
        for x0, x1 in ((0, 0.55), (0.45, 1)):
            left, top = int(width * x0), int(height * y0)
            right, bottom = (
                min(width, int(width * x1 + 0.5)),
                min(height, int(height * y1 + 0.5)),
            )
            data = render_page(
                pdf, page, scale=3200, crop=(left, top, right - left, bottom - top)
            )
            pieces.append(
                {
                    "bytes": data,
                    "region": [
                        left / width,
                        top / height,
                        right / width,
                        bottom / height,
                    ],
                    "view": "tile",
                }
            )
    return pieces


def render_page_region(pdf: Path, page: int, region: list[float]) -> dict:
    """Render a requested region in the displayed, rotated CropBox space.

    This selects source pixels only. The caller decides relevance and whether
    axes/captions/context are sufficient; bounds do not establish support.
    """
    if (
        not isinstance(region, (list, tuple))
        or len(region) != 4
        or any(type(v) not in {int, float} or not math.isfinite(v) for v in region)
        or not 0 <= region[0] < region[2] <= 1
        or not 0 <= region[1] < region[3] <= 1
    ):
        raise ProcessingError("invalid_page_region")
    overview = render_page(pdf, page, scale=3200)
    if len(overview) < 24 or overview[12:16] != b"IHDR":
        raise ProcessingError("invalid_page_image")
    width, height = struct.unpack(">II", overview[16:24])
    if not (1 <= width <= 3200 and 1 <= height <= 3200):
        raise ProcessingError("page_image_budget_exceeded")
    left, top = math.floor(width * region[0]), math.floor(height * region[1])
    right, bottom = math.ceil(width * region[2]), math.ceil(height * region[3])
    pixels = (left, top, right - left, bottom - top)
    data = (
        overview
        if pixels == (0, 0, width, height)
        else render_page(pdf, page, scale=3200, crop=pixels)
    )
    return {
        "bytes": data,
        "requested_region": list(region),
        "region": [left / width, top / height, right / width, bottom / height],
        "coordinates": "displayed-cropbox-normalized-top-left",
        "full_render_size": [width, height],
        "crop_pixels_xywh": list(pixels),
        "renderer": "pdftoppm-cropbox-region3200/v1",
        "view": "region",
    }


def _corpus(sources: list[Source]) -> Corpus:
    entries = [
        CorpusDocument(s.artifact.path, s.pdf, s.artifact, s.artifact.document)
        for s in sources
        if s.artifact
    ]
    paths = [str(p.parent) for e in entries for p in (e.path, e.pdf)]
    try:
        root = Path(os.path.commonpath(paths)) if paths else Path.cwd()
    except ValueError:
        raise ValueError(
            "one material group must use the same filesystem drive"
        ) from None
    return Corpus(root, entries, [], [])


_NATIVE_XLSX_NOTE_PREFIX = "Native XLSX coordinate evidence"


def task_has_si(task: dict, sources: list[Source] | None = None) -> bool:
    """Return True if the task documents or verified sources include SI materials."""
    if sources is not None:
        for source in sources:
            if source.identity.get("document_role") == "SUPPLEMENT":
                return True
            if source.tabular_sources:
                return True
    if task.get("table_notices"):
        return True
    for doc in task.get("documents", []):
        if doc.get("tabular_sources") or doc.get("table_notices"):
            return True
        if any(
            isinstance(note, str)
            and (
                note.startswith(TABULAR_EVIDENCE_PREFIX)
                or note.startswith(_NATIVE_XLSX_NOTE_PREFIX)
            )
            for note in doc.get("notes", [])
        ):
            return True
    return False


def verify_task_material_boundary(
    task: dict,
    sources: list[Source],
    *,
    include_si: bool | None = None,
    expected_mode: str | None = None,
) -> None:
    """Fail closed if task/sources violate confirmed mode, parent binding, or SI boundary."""
    if expected_mode is not None and task.get("mode") != expected_mode:
        raise ProcessingError("scope_mode_mismatch")
    doc_by_id = {d["id"]: d for d in task.get("documents", [])}
    article_keys: set[tuple[str, str | None]] = set()
    article_shas: set[str] = set()
    for source in sources:
        sid = source.config.get("id")
        if sid not in doc_by_id:
            raise ProcessingError("source_outside_task_scope")
        source.verify()
        if source.identity.get("document_role") == "ARTICLE":
            pdf_sha = str(source.identity.get("pdf_sha256") or "").casefold()
            article_shas.add(pdf_sha)
            article_keys.add((pdf_sha, source.identity.get("article_id")))
    if article_shas:
        for source in sources:
            if source.identity.get("document_role") == "SUPPLEMENT":
                parent = source.identity.get("parent") or {}
                parent_sha = str(parent.get("pdf_sha256") or "").casefold()
                parent_aid = parent.get("article_id")
                if not parent_sha or parent_sha not in article_shas:
                    raise ProcessingError("supplement_parent_outside_task_scope")
                if (
                    parent_aid is not None
                    and (parent_sha, parent_aid) not in article_keys
                ):
                    raise ProcessingError("supplement_parent_outside_task_scope")
    if include_si is False and task_has_si(task, sources):
        raise ProcessingError("scope_si_excluded_mismatch")
    if task.get("mode") in {"local", "parsed"}:
        if task.get("verify_original") or any(
            d.get("image_pages") for d in task.get("documents", [])
        ):
            raise ValueError("page image inputs require hybrid or direct mode")


def build_package(
    task: dict,
    sources: list[Source],
    *,
    additions: dict[str, list[int]] | None = None,
    parent_id: str | None = None,
    reason: str = "initial selection",
) -> tuple[dict, list[dict]]:
    additions = additions or {}
    task_doc_ids = {d["id"] for d in task.get("documents", [])}
    if any(s.config.get("id") not in task_doc_ids for s in sources):
        raise ProcessingError("source_outside_task_scope")
    if task.get("mode") == "local" and additions:
        raise ValueError("local mode cannot request supplement pages")
    if set(additions) - {s.config["id"] for s in sources}:
        raise ProcessingError("supplement_outside_scope")
    selected = {}
    image_pages = {}
    for source in sources:
        source.verify()
        config = source.config
        sid = config["id"]
        count = source.identity["page_count"]
        extra = additions.get(sid, [])
        if any(type(p) is not int or not 1 <= p <= count for p in extra):
            raise ProcessingError("page_out_of_bounds")
        pages = config.get("pages")
        if pages is None and task.get("query") and task["mode"] != "direct":
            report = search_corpus(
                _corpus([source]), task["query"], mode="or", limit=10
            )
            selected_pack = (
                build_evidence_pack(
                    _corpus([source]),
                    report=report,
                    selectors=[str(h["number"]) for h in report["hits"]],
                    context_pages=task["context_pages"],
                )
                if report["hits"]
                else None
            )
            pages = (
                selected_pack["included"][0]["pages_requested"] if selected_pack else []
            )
            tabular_notes = [
                n
                for n in config.get("notes", [])
                if isinstance(n, str) and n.startswith(TABULAR_EVIDENCE_PREFIX)
            ]
            tabular_haystack_parts = list(tabular_notes)
            for ts in source.tabular_sources:
                if ts.get("attachment_filename"):
                    tabular_haystack_parts.append(str(ts["attachment_filename"]))
                for cell in ts.get("cell_index", {}).values():
                    if cell.get("literal") is not None:
                        tabular_haystack_parts.append(
                            f"{cell.get('cell_ref')}={cell['literal']}"
                        )
            for notice in config.get("table_notices") or []:
                if notice.get("filename"):
                    tabular_haystack_parts.append(str(notice["filename"]))
                tabular_haystack_parts.extend(
                    str(s) for s in (notice.get("available_sheets") or [])
                )
            if (
                tabular_haystack_parts
                and count >= 1
                and 1 not in pages
                and match_score(
                    "\n".join(tabular_haystack_parts),
                    query_terms(task["query"], exact=False),
                    mode="or",
                )
                is not None
            ):
                pages = sorted({*pages, 1})
        if pages is None:
            pages = list(range(1, count + 1))
        selected[sid] = sorted(set(pages) | set(extra))
        visual = config.get("image_pages", [])
        if task["mode"] == "direct":
            visual = config.get("image_pages", config.get("pages", []))
            selected[sid] = sorted(set(visual) | set(extra))
        if task["mode"] == "direct" or task["verify_original"]:
            visual = sorted(set(visual) | set(selected[sid]))
        elif task["mode"] == "hybrid":
            visual = sorted(set(visual) | set(extra))
        if task["mode"] in {"local", "parsed"}:
            if visual or task["verify_original"]:
                raise ValueError("page image inputs require hybrid or direct mode")
            visual = []
        image_pages[sid] = visual
    image_count = sum(
        len(image_pages[s.config["id"]])
        * (5 if s.config.get("image_layout") == "page_and_tiles" else 1)
        for s in sources
    )
    if image_count > task["budget"]["max_images"]:
        raise ProcessingError("image_budget_exceeded")
    parsed = [s for s in sources if s.artifact and task["mode"] != "direct"]
    evidence = (
        build_evidence_pack(
            _corpus(parsed),
            document_pages={
                s.artifact.document["artifact_id"]: selected[s.config["id"]]
                for s in parsed
            },
        )
        if parsed
        else {"included": []}
    )
    by_id = {e["parsed_artifact_id"]: e for e in evidence["included"]}
    documents = []
    images = []
    image_manifest = []
    for source in sources:
        sid = source.config["id"]
        # Text and image selection are independent. Coverage includes either,
        # but the evidence pack above still contains only selected text pages.
        covered_pages = sorted(set(selected[sid]) | set(image_pages[sid]))
        entry = (
            deepcopy(by_id.get(source.artifact.document["artifact_id"], {}))
            if source in parsed
            else {}
        )
        # Locators are local metadata, never part of remote material.
        for key in ("pdf", "artifact", "source"):
            entry.pop(key, None)
        entry.update(
            {
                "id": sid,
                "source": source.identity,
                "locators": {
                    "pdf": str(source.pdf),
                    "sidecar": str(source.sidecar),
                    "artifact": str(source.artifact.path) if source.artifact else None,
                },
                "pages_requested": covered_pages,
                "omitted_pages": sorted(
                    set(range(1, source.identity["page_count"] + 1))
                    - set(covered_pages)
                ),
                "notes": source.config.get("notes", []),
                "corrections": source.config.get("corrections", []),
            }
        )
        entry.setdefault("parsed_artifact_id", None)
        entry.setdefault("blocks", [])
        source_config = source.config
        doc_tabular_sources = deepcopy(source.tabular_sources)
        if not doc_tabular_sources:
            doc_tabular_sources = _derive_tabular_sources_from_notes(
                source_config, source.identity
            )
        if doc_tabular_sources:
            entry["tabular_sources"] = doc_tabular_sources
        doc_table_notices = list(deepcopy(source_config.get("table_notices") or []))
        for ts in doc_tabular_sources:
            for notice in ts.get("table_notices") or []:
                if notice not in doc_table_notices:
                    doc_table_notices.append(deepcopy(notice))
        if doc_table_notices:
            entry["table_notices"] = doc_table_notices
        for page in image_pages[sid]:
            tiled = source.config.get("image_layout") == "page_and_tiles"
            pieces = (
                render_page_tiles(source.pdf, page)
                if tiled
                else [{"bytes": render_page(source.pdf, page)}]
            )
            for piece in pieces:
                data = piece["bytes"]
                descriptor = {
                    "source_id": sid,
                    "page": page,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "renderer": "pdftoppm-cropbox-tiles3200/v1"
                    if tiled
                    else "pdftoppm-cropbox-scale1600/v1",
                }
                if tiled:
                    descriptor.update(
                        region=piece["region"],
                        view=piece["view"],
                        coordinates="displayed-cropbox-normalized-top-left",
                    )
                images.append({**descriptor, "bytes": data})
                image_manifest.append(descriptor)
        source.verify()
        documents.append(entry)
    package = {
        "schema": PACKAGE_SCHEMA,
        "builder_version": BUILDER_VERSION,
        "task_id": task["id"],
        "task_fingerprint": digest(task),
        "mode": task["mode"],
        "parent_id": parent_id,
        "reason": reason,
        "additions": additions,
        "documents": documents,
        "images": image_manifest,
    }
    if (
        len(json.dumps(model_material(package), ensure_ascii=False))
        > task["budget"]["max_input_characters"]
    ):
        raise ProcessingError("material_budget_exceeded")
    package["artifact_id"] = "an:task-package:sha256:" + digest(package)
    return package, images
