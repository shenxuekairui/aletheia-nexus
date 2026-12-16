"""Local workbench adapters for existing parsing, search and research services.

The UI works with library IDs. Research artifacts always bind immutable copies,
so reorganizing a library cannot silently change a historical research input.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock, local
from typing import Any
from uuid import uuid4

import aletheia_nexus.content.parser as content_parser
from aletheia_nexus.content.backends import (
    AdaptiveOcrBackend,
    TesseractOcrBackend,
    TesseractOcrConfig,
)
from aletheia_nexus.content.corpus import (
    Corpus,
    CorpusDocument,
    attach_review_locations,
    content_units,
    search_corpus,
)
from aletheia_nexus.content.evidence import (
    build_evidence_pack,
    evidence_markdown,
    finalize_evidence_pack,
)
from aletheia_nexus.content.export import write_ai_export
from aletheia_nexus.content.gate import _pdf_validation_session, sha256_file
from aletheia_nexus.content.parser import ParserConfig
from aletheia_nexus.content.query import match_score, query_terms
from aletheia_nexus.content.service import parse_document
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path, find_json_path
from aletheia_nexus.core.consent import (
    ConsentError,
    canonical_digest,
    compute_scope_digest,
    consume_consent_grant,
    research_execute_fingerprint,
    research_plan_fingerprint,
)
from aletheia_nexus.core.identifiers.doi import normalize_doi
from aletheia_nexus.core.logging_utils import is_reparse_point
from aletheia_nexus.processing.contracts import TASK_SCHEMA, digest, validate_task
from aletheia_nexus.processing.engine import write_json
from aletheia_nexus.processing.materials import (
    TABULAR_EVIDENCE_PREFIX,
    extract_supplied_tabular_cell_index,
    tabular_cells_discrepancies,
    verify_task_material_boundary,
)
from aletheia_nexus.processing.native_table import (
    NativeTableLimitError,
    build_tabular_cell_index,
    format_native_table_evidence,
    make_table_notice,
    native_table_notes,
    read_native_delimited,
    read_native_xlsx,
    summarize_tabular_sheets,
)
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.processing.results import (
    _document_tabular_sources,
    _parse_tabular_citation,
    _tabular_literal_matches,
    export_results,
    revise_result,
    verify_result,
    verify_tabular_sources_on_disk,
)
from aletheia_nexus.research_app import ResearchApplication, _snapshot_paths, read_json
from aletheia_nexus.research_planner import (
    DEFAULT_MODEL,
    draft_task,
    planning_request,
)

from .research_live import LiveResearchRuns, material_groups

_TABULAR_SI_ROLES = frozenset({"SUPPLEMENT", "SI", "DATA", "SOURCE_DATA"})
_TABULAR_SI_SUFFIXES = frozenset({".xlsx", ".csv", ".tsv"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TABULAR_COORD_RE = re.compile(r"^(.+)!([A-Z]+)([1-9][0-9]*)$")


def _tabular_hit_id(
    paper_id: str,
    attachment_id: str,
    att_sha256: str,
    receipt_sha256: str,
    sheet_name: str,
    row_num: int,
) -> str:
    raw = (
        f"{paper_id}:{attachment_id}:{att_sha256.casefold()}:"
        f"{receipt_sha256.casefold()}:{sheet_name}:row:{row_num}"
    )
    return "hit:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _extract_tabular_row(
    row: dict, sheet_name: str
) -> tuple[list[dict], list[dict], str]:
    """Reconstruct canonical row cells and display text from a native table row."""
    row_num = int(row["row"])
    all_cells: list[dict] = []
    display_cells: list[dict] = []
    for cell in row.get("cells", []):
        col = str(cell[0])
        literal = cell[1]
        value_kind = cell[2] if len(cell) > 2 else None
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
            formula if formula is not None else ("shared" if formula_attrs else None)
        )
        cached_value = (
            literal
            if is_formula and cache_state == "cached" and literal is not None
            else None
        )
        is_blank = (not is_formula) and (literal is None or literal == "")
        cell_coord = f"{col}{row_num}"
        full_coord = f"{sheet_name}!{cell_coord}"
        cell_entry = {
            "column": col,
            "cell": cell_coord,
            "coordinate": full_coord,
            "literal": literal,
            "value_kind": "blank" if is_blank and value_kind is None else value_kind,
            "formula": resolved_formula,
            "cached_value": cached_value,
            "cache_state": cache_state or "not_a_formula",
            "number_format": number_format,
            "is_blank": is_blank,
        }
        all_cells.append(cell_entry)
        if is_blank:
            continue
        if literal is None:
            formula_label = (
                resolved_formula if resolved_formula is not None else "shared"
            )
            display = f"{full_coord}=[formula={formula_label}; cache={cache_state}]"
        else:
            safe_val = (
                json.dumps(literal, ensure_ascii=False)
                if ("\n" in literal or "\r" in literal or "\t" in literal)
                else literal
            )
            if resolved_formula is not None:
                display = f"{full_coord}={safe_val} [formula={resolved_formula}]"
            else:
                display = f"{full_coord}={safe_val}"
        display_cells.append(
            {
                **cell_entry,
                "display": display,
            }
        )
    row_text = " | ".join(c["display"] for c in display_cells)
    return all_cells, display_cells, row_text


_NATIVE_XLSX_NOTE_PREFIX = "Native XLSX coordinate evidence"
_LOCAL_UNVERIFIED_PDF_NOTE = (
    "本地文件，标题采用文件名；DOI和文献角色未经核实。"
    "按独立主文登记，不代表已确认其角色；可能的SI未绑定。"
)
_TABULAR_CELL_KEYS = frozenset(
    {
        "sheet",
        "cell",
        "cell_ref",
        "row",
        "column",
        "literal",
        "literal_value",
        "value_kind",
        "formula",
        "formula_attributes",
        "cached_value",
        "cache_state",
        "number_format",
        "unit",
        "is_blank",
    }
)


def _build_tabular_source_entry(material: dict, validated_tab: dict) -> dict:
    view = validated_tab["view"]
    cell_index = build_tabular_cell_index(view)
    cells = [
        {k: v for k, v in cell.items() if k in _TABULAR_CELL_KEYS}
        for cell in cell_index.values()
    ]
    sheets = summarize_tabular_sheets(view)
    unselected = [
        {
            "sheet": str(s.get("sheet") or ""),
            "state": str(s.get("state") or "visible"),
            "reason": str(s.get("reason") or "not_selected_by_user_not_read"),
        }
        for s in (view.get("unselected_sheets") or [])
    ]
    att_path = validated_tab["att_path"]
    return {
        "paper_id": str(material["paper_id"]),
        "source_id": str(material["id"]),
        "attachment_id": str(validated_tab["id"]),
        "attachment_filename": str(validated_tab["filename"]),
        "attachment_sha256": str(validated_tab["att_sha256"]),
        "receipt_sha256": str(validated_tab["receipt_sha256"]),
        "path": str(att_path),
        "receipt_path": str(validated_tab["receipt_path"]),
        "role": str(validated_tab["role"]),
        "source_format": str(
            view.get("source_format") or att_path.suffix.lower().lstrip(".")
        ),
        "populated_cells": int(view.get("populated_cells") or len(cells)),
        "sheets": sheets,
        "unselected_sheets": unselected,
        "cells": cells,
        "table_notices": list(view.get("table_notices") or []),
        "warnings": [str(w) for w in (view.get("warnings") or [])],
    }


def _table_notice(paper_id: str, filename: str, exc: NativeTableLimitError) -> dict:
    reason = getattr(exc, "reason", None)
    if reason not in {"max_cells_exceeded", "max_bytes_exceeded"}:
        reason = (
            "max_cells_exceeded" if "max_cells" in str(exc) else "max_bytes_exceeded"
        )
    return {
        "paper_id": paper_id,
        "filename": filename,
        "reason": reason,
        "available_sheets": list(exc.available_sheets),
        "detail": str(exc),
    }


class _WorkbenchApplication(ResearchApplication):
    """Forward native, per-document progress without changing engine semantics."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.current = local()

    def _start_job(self, receipt, execute, *, background):
        callback = getattr(self.current, "on_start", None)
        if callback is not None:
            callback(receipt)
        return super()._start_job(receipt, execute, background=background)

    def _progress(self, receipt, row):
        super()._progress(receipt, row)
        context = getattr(self.current, "context", None)
        if context is not None:
            context.record(
                row.get("document_id", row.get("id", "research")),
                row.get("status", "RUNNING"),
                native=row,
            )
            self.current.progress_count = getattr(self.current, "progress_count", 0) + 1
            context.progress(
                self.current.progress_count,
                self.current.progress_total,
                stage="research",
                native_job_id=receipt["job_id"],
                native=row,
            )
            # The native engine reaches this callback after a paper completes.
            # A charged/in-flight request is never represented as cancelled.
            from .jobs import TaskCancelled

            try:
                context.checkpoint()
            except TaskCancelled:
                self.current.cancelled_at_boundary = True
                raise


class WorkbenchResearch:
    def __init__(self, library, workspace: str | Path, *, relocations=None):
        self.library = library
        self.workspace = Path(workspace).resolve() / "research-workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.app = _WorkbenchApplication(
            [library.root],
            self.workspace,
            remote=True,
            network=False,
            relocations=relocations,
        )
        self.live = LiveResearchRuns(self.app)
        self.index_path = self.workspace / "document-index.json"
        self.active_path = self.workspace / "active-parsed-versions.json"
        self._lock = RLock()
        self._search_lock = RLock()
        self._search_session = None
        self._search_cache_max_bytes = 128 * 1024 * 1024
        self._search_cache_closed = False
        self.last_table_notices: list[dict] = []

    def _index(self) -> dict:
        if not self.index_path.exists():
            return {}
        value = read_json(self.index_path)
        if not isinstance(value, dict):
            raise ValueError("Invalid workbench document index")
        from aletheia_nexus.storage_paths import relocate_values

        return relocate_values(value, self.app.relocations)

    def _remember(
        self,
        key: str,
        document: dict,
        *,
        options=None,
        parser_version: str | None = None,
        execution_fingerprint: str | None = None,
    ) -> None:
        with self._lock:
            index = self._index()
            versions = index.setdefault(key, [])
            if not any(v["document"] == document for v in versions):
                entry = {
                    "document": document,
                    "options": options or {},
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
                if parser_version is not None:
                    entry["parser_version"] = parser_version
                if execution_fingerprint is not None:
                    entry["execution_fingerprint"] = execution_fingerprint
                versions.append(entry)
            write_json(self.index_path, index, overwrite=True)

    def _active_versions(self):
        from aletheia_nexus.storage_paths import relocate_values

        return (
            relocate_values(read_json(self.active_path), self.app.relocations)
            if self.active_path.exists()
            else {}
        )

    def _activate(self, key, document):
        with self._lock:
            active = self._active_versions()
            active[key] = document["artifact"]
            write_json(self.active_path, active, overwrite=True)

    def library_source_map(self):
        """Resolve frozen sources to current papers by source hashes, never names."""
        result = {}
        try:
            papers = self.library.scan()["items"]
        except (OSError, ValueError, RuntimeError):
            return result
        for paper in papers:
            try:
                entries = [
                    (
                        paper.get("pdf_sha256") or sha256_file(Path(paper["pdf_path"])),
                        paper["sidecar_path"],
                    )
                ]
            except (OSError, ValueError, KeyError):
                continue
            entries.extend(
                (a.get("sha256"), a.get("sidecar_path"))
                for a in paper.get("attachments", [])
            )
            for pdf_hash, sidecar in entries:
                if pdf_hash and sidecar:
                    try:
                        result[(pdf_hash, sha256_file(self.app.path(sidecar)))] = paper[
                            "id"
                        ]
                    except (OSError, ValueError, RuntimeError):
                        continue
        return result

    def _record_research_associations(
        self, checked, receipt, *, allow_extra_pages=False
    ):
        mapping = self.library_source_map()
        paper_ids = {
            mapping.get((d["pdf_sha256"], d["acquisition_sidecar_sha256"]))
            for d in checked["documents"]
        } - {None}
        native = receipt.get("native_receipt") or receipt
        job_id = native.get("job_id")
        if not job_id:
            return receipt
        warnings = []
        for paper_id in paper_ids:
            try:
                paper = self.library.get(paper_id)
                history = deepcopy(
                    (paper.get("metadata") or {}).get("research_tasks", [])
                )
                entry = {
                    "job_id": job_id,
                    "task_id": checked["task"]["id"],
                    "status": receipt["status"],
                    "fingerprint": checked["task_fingerprint"],
                    "run_directory": native.get("run_directory"),
                    "extra_pages_authorized": allow_extra_pages,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                history = [
                    h
                    for h in history
                    if not isinstance(h, dict) or h.get("job_id") != job_id
                ]
                self.library.update_metadata(paper_id, research_tasks=[*history, entry])
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                warnings.append(
                    "研究结果已保存，但当前文库的任务关联未能更新；请查看原生运行历史。"
                )
        if warnings:
            return {**receipt, "library_warnings": warnings}
        return receipt

    def validate_plan(self, task):
        checked = self.app.validate_research_task(task)
        mains = {}
        for source in checked["documents"]:
            if source["document_role"] == "ARTICLE":
                mains.setdefault(source["pdf_sha256"], []).append(source["id"])
        if any(
            source["document_role"] == "SUPPLEMENT"
            and len(mains.get((source.get("parent") or {}).get("pdf_sha256"), [])) > 1
            for source in checked["documents"]
        ):
            raise ProcessingError("supplement_parent_ambiguous_same_pdf_bytes")
        return checked

    def build_allowed_material_manifest(
        self,
        basket_ids: list[str] | tuple[str, ...],
        *,
        include_si: bool,
    ) -> dict:
        """Build the canonical server-side allowed material manifest from verified registry & receipts."""
        unique_ids = list(dict.fromkeys(str(pid) for pid in basket_ids if pid))
        if not unique_ids:
            raise ValueError("请先在选材篮或文献库选定至少一篇论文。")
        by_id = {r["id"]: r for r in self.library.scan()["items"]}
        articles: list[dict] = []
        articles_by_pair: dict[tuple[str, str], dict] = {}
        pdf_supplements_by_pair: dict[tuple[str, str], dict] = {}
        authorized_summary: list[dict] = []

        for pid in unique_ids:
            paper = by_id.get(pid)
            if not isinstance(paper, dict):
                raise ValueError(
                    "选材篮中的文献已缺失或不再有效，请刷新文库后重新生成计划。"
                )
            raw_pdf = paper.get("pdf_path")
            raw_sidecar = paper.get("sidecar_path")
            if not raw_pdf or not raw_sidecar:
                raise ValueError("选中文献缺少来源记录，请重新核对选材范围。")
            try:
                pdf_path = self.app.path(raw_pdf)
                sidecar_path = self.app.path(raw_sidecar)
                source = self.app.check_document(
                    {"id": pid, "pdf": str(pdf_path), "sidecar": str(sidecar_path)},
                    "direct",
                )
            except (OSError, ValueError, RuntimeError) as exc:
                raise ValueError(f"选材来源校验失败：{exc}") from None
            if source.identity.get("document_role") != "ARTICLE":
                raise ValueError("选材篮主文献角色无效，请刷新文库后重新生成计划。")
            pdf_sha = str(source.identity["pdf_sha256"]).casefold()
            sidecar_sha = str(source.identity["acquisition_sidecar_sha256"]).casefold()
            if re.fullmatch(r"paper_[a-f0-9]{24}", pid):
                recorded_hash = str(paper.get("pdf_sha256") or pdf_sha).casefold()
                if recorded_hash != pdf_sha:
                    raise ValueError("选材篮文献摘要与磁盘不一致，请刷新文库。")
                expected_pid = (
                    "paper_"
                    + hashlib.sha256(
                        f"{recorded_hash}:{sidecar_sha}".encode()
                    ).hexdigest()[:24]
                )
                if expected_pid != pid:
                    raise ValueError("选材篮文献身份校验失败，请刷新文库。")

            article_entry: dict = {
                "paper_id": pid,
                "article_id": source.identity["article_id"],
                "title": source.identity.get("title"),
                "doi": source.identity.get("doi"),
                "pdf_path": str(pdf_path),
                "pdf_sha256": pdf_sha,
                "sidecar_path": str(sidecar_path),
                "sidecar_sha256": sidecar_sha,
                "page_count": source.identity["page_count"],
                "pdf_supplements": [],
                "tabular_attachments": [],
                "table_notices": [],
            }

            if include_si:
                seen_supp: set[tuple[str, str]] = set()
                seen_tab: set[tuple[str, str]] = set()
                for attachment in paper.get("attachments") or []:
                    att_raw_path = attachment.get("path", attachment.get("pdf_path"))
                    if not att_raw_path:
                        continue
                    suffix = Path(att_raw_path).suffix.lower()
                    role = str(attachment.get("role") or "SUPPLEMENT")
                    if suffix == ".pdf" and role in {"SUPPLEMENT", "SI"}:
                        att_id = str(
                            attachment.get("id")
                            or ("si_" + str(attachment.get("sha256", ""))[:16])
                        )
                        try:
                            att_pdf = self.app.path(att_raw_path)
                            att_sidecar = self.app.path(
                                attachment.get("sidecar_path")
                                or str(acquisition_sidecar_path(att_raw_path))
                            )
                            att_source = self.app.check_document(
                                {
                                    "id": att_id,
                                    "pdf": str(att_pdf),
                                    "sidecar": str(att_sidecar),
                                },
                                "direct",
                            )
                        except (OSError, ValueError, RuntimeError):
                            continue
                        parent = att_source.identity.get("parent") or {}
                        if (
                            att_source.identity.get("document_role") != "SUPPLEMENT"
                            or str(parent.get("pdf_sha256") or "").casefold() != pdf_sha
                            or parent.get("article_id") != source.identity["article_id"]
                            or attachment.get("parent_id") not in {None, pid}
                            or (
                                attachment.get("parent_sha256") is not None
                                and str(attachment["parent_sha256"]).casefold()
                                != pdf_sha
                            )
                        ):
                            continue
                        supp_pdf_sha = str(att_source.identity["pdf_sha256"]).casefold()
                        supp_sidecar_sha = str(
                            att_source.identity["acquisition_sidecar_sha256"]
                        ).casefold()
                        supp_pair = (supp_pdf_sha, supp_sidecar_sha)
                        if supp_pair in seen_supp:
                            continue
                        seen_supp.add(supp_pair)
                        supp_entry = {
                            "paper_id": pid,
                            "parent_pdf_sha256": pdf_sha,
                            "parent_article_id": source.identity["article_id"],
                            "attachment_id": att_id,
                            "role": role,
                            "filename": att_pdf.name,
                            "pdf_path": str(att_pdf),
                            "pdf_sha256": supp_pdf_sha,
                            "sidecar_path": str(att_sidecar),
                            "sidecar_sha256": supp_sidecar_sha,
                        }
                        article_entry["pdf_supplements"].append(supp_entry)
                        pdf_supplements_by_pair[supp_pair] = supp_entry
                    elif suffix in _TABULAR_SI_SUFFIXES and role in _TABULAR_SI_ROLES:
                        att_name = Path(att_raw_path).name or "attachment"
                        try:
                            validated_tab = self._validate_tabular_attachment(
                                attachment, pid, source.identity
                            )
                        except NativeTableLimitError as exc:
                            notice = make_table_notice(
                                paper_id=pid,
                                source_id=pid,
                                attachment_id=attachment.get(
                                    "id",
                                    "si_" + str(attachment.get("sha256", ""))[:16],
                                ),
                                filename=att_name,
                                attachment_sha256=attachment.get("sha256"),
                                reason=(
                                    exc.reason
                                    if getattr(exc, "reason", None)
                                    in {"max_cells_exceeded", "max_bytes_exceeded"}
                                    else (
                                        "max_cells_exceeded"
                                        if "max_cells" in str(exc)
                                        else "max_bytes_exceeded"
                                    )
                                ),
                                available_sheets=exc.available_sheets,
                                detail=str(exc),
                            )
                            article_entry["table_notices"].append(notice)
                            continue
                        except (OSError, ValueError, RuntimeError):
                            continue
                        tab_key = (
                            str(validated_tab["att_sha256"]).casefold(),
                            str(validated_tab["receipt_sha256"]).casefold(),
                        )
                        if tab_key in seen_tab:
                            continue
                        seen_tab.add(tab_key)
                        view = validated_tab["view"]
                        tab_entry = {
                            "paper_id": pid,
                            "parent_pdf_sha256": pdf_sha,
                            "parent_article_id": source.identity["article_id"],
                            "attachment_id": str(validated_tab["id"]),
                            "role": str(validated_tab["role"]),
                            "filename": str(validated_tab["filename"]),
                            "path": str(validated_tab["att_path"]),
                            "attachment_sha256": tab_key[0],
                            "receipt_path": str(validated_tab["receipt_path"]),
                            "receipt_sha256": tab_key[1],
                            "source_format": str(
                                view.get("source_format")
                                or validated_tab["att_path"].suffix.lower().lstrip(".")
                            ),
                            "sheets": summarize_tabular_sheets(view),
                            "cell_index": build_tabular_cell_index(view),
                            "note": validated_tab["note"],
                            "view": view,
                        }
                        article_entry["tabular_attachments"].append(tab_entry)

            articles.append(article_entry)
            articles_by_pair[(pdf_sha, sidecar_sha)] = article_entry
            authorized_summary.append(
                {
                    "paper_id": pid,
                    "pdf_sha256": pdf_sha,
                    "sidecar_sha256": sidecar_sha,
                    "attachments": sorted(
                        [
                            {
                                "parent_id": pid,
                                "parent_pdf_sha256": pdf_sha,
                                "attachment_id": s["attachment_id"],
                                "role": s["role"],
                                "attachment_sha256": s["pdf_sha256"],
                                "receipt_sha256": s["sidecar_sha256"],
                            }
                            for s in article_entry["pdf_supplements"]
                        ]
                        + [
                            {
                                "parent_id": pid,
                                "parent_pdf_sha256": pdf_sha,
                                "attachment_id": t["attachment_id"],
                                "role": t["role"],
                                "attachment_sha256": t["attachment_sha256"],
                                "receipt_sha256": t["receipt_sha256"],
                            }
                            for t in article_entry["tabular_attachments"]
                        ],
                        key=lambda a: (
                            a["attachment_id"],
                            a["attachment_sha256"],
                            a["receipt_sha256"],
                        ),
                    ),
                }
            )
        authorized_summary.sort(key=lambda item: item["paper_id"])
        return {
            "basket_ids": unique_ids,
            "include_si": bool(include_si),
            "articles": articles,
            "articles_by_pair": articles_by_pair,
            "pdf_supplements_by_pair": pdf_supplements_by_pair,
            "authorized_materials": authorized_summary,
        }

    def validate_task_against_manifest(
        self,
        checked: dict,
        *,
        basket_ids: list[str] | tuple[str, ...],
        include_si: bool,
        manifest: dict | None = None,
    ) -> dict:
        """Enforce server-side allowed-material manifest across every doc, SI, table, cell, note, and notice."""
        allowed = manifest or self.build_allowed_material_manifest(
            basket_ids, include_si=include_si
        )
        task = checked["task"]
        task_docs = task.get("documents") or []
        checked_docs = checked.get("documents") or []
        if not task_docs or len(task_docs) != len(checked_docs):
            raise ValueError("研究计划文档列表无效，请重新生成研究计划。")
        if not include_si and task.get("table_notices"):
            raise ValueError(
                "编辑后的计划 JSON 仍包含 SI 文献或表格 SI 内容，与当前未勾选 SI 的范围冲突。"
            )

        seen_article_pairs: set[tuple[str, str]] = set()
        article_doc_count = 0

        for task_doc, checked_doc in zip(task_docs, checked_docs):
            role = checked_doc.get("document_role")
            pair = (
                str(checked_doc.get("pdf_sha256") or "").casefold(),
                str(checked_doc.get("acquisition_sidecar_sha256") or "").casefold(),
            )
            if role == "ARTICLE":
                article_doc_count += 1
                article_entry = allowed["articles_by_pair"].get(pair)
                if article_entry is None:
                    raise ValueError(
                        "研究计划中的论文范围与当前选材篮不一致，请重新生成研究计划。"
                    )
                seen_article_pairs.add(pair)
                if not include_si:
                    if task_doc.get("tabular_sources") or task_doc.get("table_notices"):
                        raise ValueError(
                            "编辑后的计划 JSON 仍包含 SI 文献或表格 SI 内容，与当前未勾选 SI 的范围冲突。"
                        )
                    for note in task_doc.get("notes") or []:
                        if note != _LOCAL_UNVERIFIED_PDF_NOTE:
                            raise ValueError(
                                "编辑后的计划 JSON 仍包含 SI 文献、表格文本或未授权备注，与当前未勾选 SI 的范围冲突。"
                            )
                else:
                    auth_tabs = article_entry["tabular_attachments"]
                    for raw_ts in task_doc.get("tabular_sources") or []:
                        if not isinstance(raw_ts, dict):
                            raise ValueError("计划包含无效的表格 SI 描述，已拒绝。")
                        if raw_ts.get("paper_id") not in {
                            None,
                            article_entry["paper_id"],
                        } or raw_ts.get("source_id") not in {None, task_doc["id"]}:
                            raise ValueError(
                                "计划包含跨论文或未授权的表格 SI 附件，已拒绝保存或执行。"
                            )
                        req_att_id = str(raw_ts.get("attachment_id") or "")
                        req_fname = str(raw_ts.get("attachment_filename") or "")
                        req_sha = str(raw_ts.get("attachment_sha256") or "").casefold()
                        req_rsha = str(raw_ts.get("receipt_sha256") or "").casefold()
                        if not req_rsha:
                            raise ValueError(
                                "表格 SI 附件缺少不可变登记回执摘要，已拒绝保存或执行。"
                            )
                        matched_tab = None
                        for cand in auth_tabs:
                            if (
                                cand["attachment_id"] == req_att_id
                                and cand["filename"] == req_fname
                                and cand["attachment_sha256"] == req_sha
                                and cand["receipt_sha256"] == req_rsha
                            ):
                                matched_tab = cand
                                break
                        if matched_tab is None:
                            raise ValueError(
                                "计划包含未授权或跨论文的表格 SI 附件，已拒绝保存或执行。"
                            )
                        if raw_ts.get("path"):
                            try:
                                resolved_ts_path = self._check_tabular_library_path(
                                    raw_ts["path"]
                                )
                            except (OSError, ValueError, RuntimeError):
                                raise ValueError(
                                    "表格 SI 路径校验失败或指向非授权位置，已拒绝。"
                                ) from None
                            if resolved_ts_path != Path(matched_tab["path"]):
                                raise ValueError(
                                    "计划包含未授权或跨论文的表格 SI 路径，已拒绝保存或执行。"
                                )
                        if raw_ts.get("receipt_path"):
                            try:
                                resolved_rc_path = self._check_tabular_library_path(
                                    raw_ts["receipt_path"]
                                )
                            except (OSError, ValueError, RuntimeError):
                                raise ValueError(
                                    "表格 SI 回执路径校验失败或指向非授权位置，已拒绝。"
                                ) from None
                            if resolved_rc_path != Path(matched_tab["receipt_path"]):
                                raise ValueError(
                                    "计划包含未授权或跨论文的表格 SI 回执，已拒绝保存或执行。"
                                )
                        supplied_cells = extract_supplied_tabular_cell_index(raw_ts)
                        if supplied_cells:
                            diffs = tabular_cells_discrepancies(
                                supplied_cells, matched_tab["cell_index"]
                            )
                            if diffs:
                                raise ValueError(
                                    "表格 SI 单元格内容与不可变原工作簿不一致，已拒绝保存或执行。"
                                )
                        if raw_ts.get("sheets"):
                            auth_sheets_by_name = {
                                s["sheet"]: s for s in matched_tab["sheets"]
                            }
                            for raw_sheet in raw_ts["sheets"]:
                                if not isinstance(raw_sheet, dict) or not raw_sheet.get(
                                    "sheet"
                                ):
                                    continue
                                sname = str(raw_sheet["sheet"])
                                if sname not in auth_sheets_by_name:
                                    raise ValueError(
                                        f"表格 SI 工作表 {sname} 不属于已授权原工作簿，已拒绝。"
                                    )
                                if (
                                    raw_sheet.get("source_part_sha256")
                                    and auth_sheets_by_name[sname].get(
                                        "source_part_sha256"
                                    )
                                    and raw_sheet["source_part_sha256"]
                                    != auth_sheets_by_name[sname]["source_part_sha256"]
                                ):
                                    raise ValueError(
                                        f"表格 SI 工作表 {sname} 摘要与原工作簿不一致，已拒绝。"
                                    )

                    allowed_notes = {
                        _LOCAL_UNVERIFIED_PDF_NOTE,
                        *(t["note"] for t in auth_tabs),
                    }
                    for note in task_doc.get("notes") or []:
                        if not isinstance(note, str):
                            raise ValueError("计划文档 notes 字段格式无效。")
                        if note in allowed_notes:
                            continue
                        if note.startswith(_NATIVE_XLSX_NOTE_PREFIX):
                            matched_native = False
                            for t in auth_tabs:
                                try:
                                    if note == native_table_notes(t["view"]):
                                        matched_native = True
                                        break
                                except (NativeTableLimitError, ValueError, KeyError):
                                    continue
                            if matched_native:
                                continue
                        raise ValueError(
                            "计划文档包含未授权、跨论文或被篡改的表格证据/备注文本，已拒绝保存或执行。"
                        )

                    auth_notices = article_entry["table_notices"]
                    for notice in task_doc.get("table_notices") or []:
                        if not isinstance(notice, dict):
                            raise ValueError("计划包含无效的表格提示条目，已拒绝。")
                        if notice.get("paper_id") not in {
                            None,
                            article_entry["paper_id"],
                        }:
                            raise ValueError(
                                "计划包含跨论文的表格超限提示，已拒绝保存或执行。"
                            )
                        matched_notice = any(
                            n.get("filename") == notice.get("filename")
                            and n.get("reason") == notice.get("reason")
                            and str(n.get("attachment_sha256") or "").casefold()
                            == str(notice.get("attachment_sha256") or "").casefold()
                            and list(n.get("available_sheets") or [])
                            == list(notice.get("available_sheets") or [])
                            and (
                                not notice.get("attachment_id")
                                or n.get("attachment_id") == notice.get("attachment_id")
                            )
                            for n in auth_notices
                        )
                        if not matched_notice:
                            raise ValueError(
                                "计划包含未授权或跨论文的表格超限提示，已拒绝保存或执行。"
                            )
            else:
                if not include_si:
                    raise ValueError(
                        "编辑后的计划 JSON 仍包含 SI 文献或表格 SI 内容，与当前未勾选 SI 的范围冲突。"
                    )
                supp_entry = allowed["pdf_supplements_by_pair"].get(pair)
                if supp_entry is None:
                    raise ValueError(
                        "计划包含未授权或不属于当前选材篮论文的 PDF 补充材料 (SI)，已拒绝保存或执行。"
                    )
                parent = checked_doc.get("parent") or {}
                if str(parent.get("pdf_sha256") or "").casefold() != supp_entry[
                    "parent_pdf_sha256"
                ] or (
                    parent.get("article_id") is not None
                    and parent.get("article_id") != supp_entry["parent_article_id"]
                ):
                    raise ValueError(
                        "PDF 补充材料 (SI) 的父文献绑定与当前选材篮不一致，已拒绝保存或执行。"
                    )
                if task_doc.get("tabular_sources") or task_doc.get("table_notices"):
                    raise ValueError(
                        "PDF 补充材料文档不得携带未授权的表格 SI 或表格提示，已拒绝。"
                    )
                for note in task_doc.get("notes") or []:
                    if note != _LOCAL_UNVERIFIED_PDF_NOTE:
                        raise ValueError(
                            "PDF 补充材料文档包含未授权的备注内容，已拒绝。"
                        )

        if seen_article_pairs != set(
            allowed["articles_by_pair"].keys()
        ) or article_doc_count != len(allowed["articles"]):
            raise ValueError(
                "研究计划中的论文范围与当前选材篮不一致，请重新生成研究计划。"
            )
        return allowed

    def verify_task_materials(
        self, checked: dict, *, include_si: bool | None = None
    ) -> None:
        """Validate task material boundaries & on-disk tabular truth even without scope_binding."""
        task = checked["task"]
        sources = [self.app.check_document(d, task["mode"]) for d in task["documents"]]
        verify_task_material_boundary(
            task,
            sources,
            include_si=include_si,
            expected_mode=task["mode"],
        )
        source_map: dict[tuple[str, str], str] | None = None
        for task_doc, checked_doc, source in zip(
            task["documents"], checked["documents"], sources
        ):
            role = checked_doc.get("document_role")
            if role != "ARTICLE":
                if task_doc.get("tabular_sources") or task_doc.get("table_notices"):
                    raise ProcessingError("tabular_source_parent_mismatch")
                if any(
                    isinstance(n, str)
                    and (
                        n.startswith(TABULAR_EVIDENCE_PREFIX)
                        or n.startswith(_NATIVE_XLSX_NOTE_PREFIX)
                    )
                    for n in (task_doc.get("notes") or [])
                ):
                    raise ProcessingError("tabular_note_outside_source_scope")
                continue
            notes = task_doc.get("notes") or []
            has_tab_notes = any(
                isinstance(n, str)
                and (
                    n.startswith(TABULAR_EVIDENCE_PREFIX)
                    or n.startswith(_NATIVE_XLSX_NOTE_PREFIX)
                )
                for n in notes
            )
            if has_tab_notes and not task_doc.get("tabular_sources"):
                if source_map is None:
                    source_map = self.library_source_map()
                pair = (
                    str(checked_doc["pdf_sha256"]).casefold(),
                    str(checked_doc["acquisition_sidecar_sha256"]).casefold(),
                )
                paper_id = source_map.get(pair)
                if paper_id is not None:
                    manifest = self.build_allowed_material_manifest(
                        [paper_id], include_si=True
                    )
                    article_entry = manifest["articles"][0]
                    auth_tabs = article_entry["tabular_attachments"]
                    allowed_notes = {
                        _LOCAL_UNVERIFIED_PDF_NOTE,
                        *(t["note"] for t in auth_tabs),
                    }
                    for note in notes:
                        if not isinstance(note, str) or note in allowed_notes:
                            continue
                        if note.startswith(_NATIVE_XLSX_NOTE_PREFIX) and any(
                            note == native_table_notes(t["view"]) for t in auth_tabs
                        ):
                            continue
                        raise ProcessingError("tabular_note_outside_source_scope")
            if task_doc.get("table_notices"):
                if source_map is None:
                    source_map = self.library_source_map()
                pair = (
                    str(checked_doc["pdf_sha256"]).casefold(),
                    str(checked_doc["acquisition_sidecar_sha256"]).casefold(),
                )
                paper_id = source_map.get(pair)
                if paper_id is not None:
                    manifest = self.build_allowed_material_manifest(
                        [paper_id], include_si=True
                    )
                    auth_notices = manifest["articles"][0]["table_notices"]
                    for notice in task_doc["table_notices"]:
                        if not any(
                            n.get("filename") == notice.get("filename")
                            and n.get("reason") == notice.get("reason")
                            and str(n.get("attachment_sha256") or "").casefold()
                            == str(notice.get("attachment_sha256") or "").casefold()
                            for n in auth_notices
                        ):
                            raise ProcessingError("tabular_notice_outside_source_scope")

    def _source_digests_for_checked(self, checked: dict) -> list[dict]:
        task_docs = checked["task"].get("documents") or []
        checked_docs = checked.get("documents") or []
        digests_out = []
        for task_doc, checked_doc in zip(task_docs, checked_docs):
            tabular_notes = [
                n
                for n in (task_doc.get("notes") or [])
                if isinstance(n, str)
                and (
                    n.startswith(TABULAR_EVIDENCE_PREFIX)
                    or n.startswith(_NATIVE_XLSX_NOTE_PREFIX)
                )
            ]
            tabular_attachments = sorted(
                [
                    {
                        "paper_id": str(ts.get("paper_id") or ""),
                        "attachment_id": str(ts.get("attachment_id") or ""),
                        "role": str(ts.get("role") or "SUPPLEMENT"),
                        "attachment_sha256": str(
                            ts.get("attachment_sha256") or ""
                        ).casefold(),
                        "receipt_sha256": (
                            str(ts["receipt_sha256"]).casefold()
                            if ts.get("receipt_sha256")
                            else None
                        ),
                        "sheets": sorted(
                            str(s.get("sheet") or "")
                            for s in (ts.get("sheets") or [])
                            if isinstance(s, dict) and s.get("sheet")
                        ),
                    }
                    for ts in (task_doc.get("tabular_sources") or [])
                    if isinstance(ts, dict)
                ],
                key=lambda item: (
                    item["attachment_id"],
                    item["attachment_sha256"],
                    item["receipt_sha256"] or "",
                ),
            )
            table_notices = sorted(
                [
                    {
                        "attachment_id": n.get("attachment_id"),
                        "attachment_sha256": (
                            str(n["attachment_sha256"]).casefold()
                            if n.get("attachment_sha256")
                            else None
                        ),
                        "filename": str(n.get("filename") or ""),
                        "reason": str(n.get("reason") or ""),
                    }
                    for n in (task_doc.get("table_notices") or [])
                    if isinstance(n, dict)
                ],
                key=lambda item: (
                    item["filename"],
                    item["attachment_sha256"] or "",
                    item["reason"],
                ),
            )
            parent_info = checked_doc.get("parent")
            entry = {
                "id": checked_doc["id"],
                "document_role": checked_doc.get("document_role"),
                "pdf_sha256": checked_doc.get("pdf_sha256"),
                "acquisition_sidecar_sha256": checked_doc.get(
                    "acquisition_sidecar_sha256"
                ),
                "parsed_artifact_id": checked_doc.get("parsed_artifact_id"),
                "pages": list(task_doc.get("pages") or []),
                "image_pages": list(task_doc.get("image_pages") or []),
                "tabular_notes_sha256": canonical_digest(tabular_notes),
                "tabular_attachments": tabular_attachments,
                "table_notices": table_notices,
            }
            if isinstance(parent_info, dict) and parent_info.get("pdf_sha256"):
                entry["parent"] = {
                    "pdf_sha256": str(parent_info.get("pdf_sha256")).casefold(),
                    "article_id": parent_info.get("article_id"),
                }
            digests_out.append(entry)
        return digests_out

    def _verify_scope_binding(self, checked: dict, scope_binding: dict) -> None:
        if not isinstance(scope_binding, dict):
            raise ProcessingError("authorization_expired_or_changed")
        if scope_binding.get("scope_unconfirmed"):
            raise ProcessingError("authorization_expired_or_changed")
        task = checked["task"]
        if (
            "task_digest" in scope_binding
            and scope_binding["task_digest"] != checked["task_fingerprint"]
        ):
            raise ProcessingError("authorization_expired_or_changed")
        if "mode" in scope_binding:
            expected_mode = str(scope_binding["mode"] or "local")
            if expected_mode == "deepseek":
                expected_mode = "parsed"
            if task["mode"] != expected_mode:
                raise ProcessingError("authorization_expired_or_changed")
        if "objective" in scope_binding and str(
            scope_binding.get("objective") or ""
        ) != str(task.get("objective") or ""):
            raise ProcessingError("authorization_expired_or_changed")
        if "query" in scope_binding and str(scope_binding.get("query") or "") != str(
            task.get("query") or ""
        ):
            raise ProcessingError("authorization_expired_or_changed")
        if "rules" in scope_binding and list(scope_binding.get("rules") or []) != list(
            task.get("rules") or []
        ):
            raise ProcessingError("authorization_expired_or_changed")
        if "context_pages" in scope_binding and int(
            scope_binding["context_pages"]
        ) != int(task.get("context_pages", 1)):
            raise ProcessingError("authorization_expired_or_changed")
        if "extraction_strategy" in scope_binding and scope_binding[
            "extraction_strategy"
        ] != (task.get("extraction_strategy") or "direct"):
            raise ProcessingError("authorization_expired_or_changed")
        if "model" in scope_binding and (scope_binding.get("model") or {}) != (
            task.get("model") or {}
        ):
            raise ProcessingError("authorization_expired_or_changed")
        if "budget" in scope_binding and (scope_binding.get("budget") or {}) != (
            task.get("budget") or {}
        ):
            raise ProcessingError("authorization_expired_or_changed")
        live_source_digests = self._source_digests_for_checked(checked)
        if (
            "source_digests" in scope_binding
            and scope_binding["source_digests"] != live_source_digests
        ):
            raise ProcessingError("authorization_expired_or_changed")
        if "basket_ids" in scope_binding:
            basket_ids = list(
                dict.fromkeys(str(x) for x in (scope_binding["basket_ids"] or []))
            )
            if not basket_ids:
                raise ProcessingError("authorization_expired_or_changed")
            eff_si = (
                bool(scope_binding["include_si"])
                if "include_si" in scope_binding
                else True
            )
            try:
                manifest = self.validate_task_against_manifest(
                    checked,
                    basket_ids=basket_ids,
                    include_si=eff_si,
                )
            except (ValueError, ProcessingError):
                raise ProcessingError("authorization_expired_or_changed") from None
            if (
                "authorized_materials" in scope_binding
                and scope_binding["authorized_materials"]
                != manifest["authorized_materials"]
            ):
                raise ProcessingError("authorization_expired_or_changed")
        elif "include_si" in scope_binding:
            sources = [
                self.app.check_document(d, task["mode"]) for d in task["documents"]
            ]
            try:
                verify_task_material_boundary(
                    task,
                    sources,
                    include_si=bool(scope_binding["include_si"]),
                    expected_mode=task["mode"],
                )
            except ProcessingError:
                raise ProcessingError("authorization_expired_or_changed") from None
        if "scope_digest" in scope_binding:
            live_meta = {
                "basket_ids": scope_binding.get("basket_ids") or [],
                "include_si": bool(scope_binding.get("include_si", False)),
                "mode": task["mode"],
                "objective": task.get("objective") or "",
                "query": task.get("query") or "",
                "rules": list(task.get("rules") or []),
                "context_pages": int(task.get("context_pages", 1)),
                "extraction_strategy": task.get("extraction_strategy") or "direct",
                "model": task.get("model") or {},
                "budget": task.get("budget") or {},
                "source_digests": live_source_digests,
                "task_digest": checked["task_fingerprint"],
            }
            if scope_binding["scope_digest"] != compute_scope_digest(live_meta):
                raise ProcessingError("authorization_expired_or_changed")

    def configure_plan(self, task, parameters, *, previous=None):
        if not isinstance(parameters, dict) or set(parameters) - {
            "rules",
            "query",
            "context_pages",
            "extraction_strategy",
        }:
            raise ValueError("取材参数仅支持研究规则、关键词、上下文页数和提取策略")
        if "rules" in parameters and (
            not isinstance(parameters["rules"], list)
            or any(not isinstance(rule, str) for rule in parameters["rules"])
        ):
            raise ValueError("研究规则需要逐行文本列表")
        if "query" in parameters and not isinstance(parameters["query"], str):
            raise ValueError("取材关键词需要文本")
        value = deepcopy(task)
        value["rules"] = list(
            dict.fromkeys([*value.get("rules", []), *parameters.get("rules", [])])
        )
        if parameters.get("query", "").strip():
            value["query"] = parameters["query"].strip()
        else:
            value.pop("query", None)
        if "context_pages" in parameters:
            value["context_pages"] = parameters["context_pages"]
        if "extraction_strategy" in parameters:
            value["extraction_strategy"] = parameters["extraction_strategy"]
        checked = self.validate_plan(value)
        path = (
            self.workspace
            / "preparations"
            / ("configured-plan-" + uuid4().hex + ".json")
        )
        write_json(path, checked["task"])
        table_notices = (
            list(previous["table_notices"])
            if isinstance(previous, dict) and "table_notices" in previous
            else list(self.last_table_notices)
        )
        return {
            **(previous or {}),
            **checked,
            "task_file": str(path),
            "planner_task_file": (previous or {}).get("task_file"),
            "table_notices": table_notices,
        }

    @staticmethod
    def ocr_summary(diagnostics, options):
        count = (diagnostics.get("quality") or {}).get("ocr_supplemented_blocks", 0)
        backend = (diagnostics.get("parser") or {}).get("backend") or {}
        configured = (
            options.get("ocr")
            if "ocr" in options
            else "ocr" in backend.get("name", "").casefold()
        )
        status = "USED" if count else "CONFIGURED" if configured else "NOT_REQUESTED"
        return status, {
            "configured": bool(configured),
            "ocr_text_blocks": count,
            "backend": backend,
            "interpretation": "是否配置及是否产生OCR文本块，不代表OCR识别或科学抽取准确率。",
        }

    def _library_root(self) -> Path:
        return Path(self.library.root).resolve()

    def _check_tabular_library_path(self, raw_path: str | Path) -> Path:
        lib_root = self._library_root()
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = lib_root / candidate
        for part in (candidate, *candidate.parents):
            if is_reparse_point(part):
                raise ProcessingError(
                    "symbolic links are not permitted for library files"
                )
            if part == lib_root:
                break
        resolved = self.app.path(candidate)
        if not resolved.is_relative_to(lib_root):
            raise ProcessingError("path_outside_allowed_directories")
        if any(part.casefold() == "_unverified" for part in resolved.parts):
            raise ProcessingError("unverified_path")
        if not resolved.is_file():
            raise FileNotFoundError(resolved)
        return resolved

    def _validate_tabular_attachment(
        self, attachment: dict, paper_id: str, parent_identity: dict
    ) -> dict:
        raw_path = attachment.get("path", attachment.get("pdf_path"))
        if not raw_path:
            raise ProcessingError("source_identity_mismatch")
        att_path = self._check_tabular_library_path(raw_path)
        receipt_candidate = find_json_path(
            att_path.with_name(att_path.name + ".attachment.json")
        )
        recorded_source = attachment.get("source")
        if receipt_candidate.exists() or is_reparse_point(receipt_candidate):
            receipt_path = self._check_tabular_library_path(receipt_candidate)
            if isinstance(recorded_source, str) and recorded_source.strip():
                if self._check_tabular_library_path(recorded_source) != receipt_path:
                    raise ProcessingError("source_identity_mismatch")
        elif (
            isinstance(recorded_source, str)
            and recorded_source.strip()
            and recorded_source.strip().endswith(".standalone.json")
        ):
            receipt_path = self._check_tabular_library_path(recorded_source)
        else:
            receipt_path = self._check_tabular_library_path(receipt_candidate)

        receipt_bytes = receipt_path.read_bytes()
        receipt_sha = hashlib.sha256(receipt_bytes).hexdigest()
        receipt = json.loads(receipt_bytes.decode("utf-8-sig"))
        if not isinstance(receipt, dict):
            raise ProcessingError("invalid_sidecar")
        schema = receipt.get("schema")
        if schema not in {
            "aletheia-nexus/local-attachment/v1",
            "aletheia-nexus/attachment-source/v1",
            "aletheia-nexus/standalone-attachment-source/v1",
        }:
            raise ProcessingError("unknown_sidecar_schema")

        att_sha = sha256_file(att_path)
        receipt_item_sha = receipt.get("sha256")
        recorded_att_sha = attachment.get("sha256")
        if (
            not isinstance(receipt_item_sha, str)
            or not _SHA256_HEX_RE.fullmatch(receipt_item_sha)
            or not isinstance(recorded_att_sha, str)
            or not _SHA256_HEX_RE.fullmatch(recorded_att_sha)
            or not (
                att_sha == receipt_item_sha.casefold() == recorded_att_sha.casefold()
            )
        ):
            raise ProcessingError("attachment hash does not match its registry")

        role = attachment.get("role", "SUPPLEMENT")
        if receipt.get("role") is not None and receipt.get("role") != role:
            raise ProcessingError("source_identity_mismatch")

        standalone_path: Path | None = None
        standalone_sha: str | None = None
        if schema == "aletheia-nexus/standalone-attachment-source/v1":
            if receipt.get("association_status") != "DOI_ONLY":
                raise ProcessingError("status_not_verified")
            parent_doi = parent_identity.get("doi")
            rec_doi = receipt.get("doi")
            if (
                parent_doi
                and rec_doi
                and normalize_doi(rec_doi) != normalize_doi(parent_doi)
            ):
                raise ProcessingError("source_identity_mismatch")
        else:
            if receipt.get("status") not in {"REGISTERED", "SAVED"}:
                raise ProcessingError("status_not_verified")
            parent = receipt.get("parent")
            if (
                not isinstance(parent, dict)
                or str(parent.get("pdf_sha256", "")).casefold()
                != parent_identity["pdf_sha256"]
                or (
                    parent.get("article_id") is not None
                    and parent.get("article_id") != parent_identity["article_id"]
                )
                or attachment.get("parent_id") not in {None, paper_id}
                or (
                    attachment.get("parent_sha256") is not None
                    and str(attachment["parent_sha256"]).casefold()
                    != parent_identity["pdf_sha256"]
                )
            ):
                raise ProcessingError("source_identity_mismatch")
            standalone_origin = receipt.get("standalone_origin")
            if isinstance(standalone_origin, dict) and standalone_origin.get(
                "source_record"
            ):
                standalone_path = self._check_tabular_library_path(
                    standalone_origin["source_record"]
                )
                standalone_bytes = standalone_path.read_bytes()
                standalone_sha = hashlib.sha256(standalone_bytes).hexdigest()
                expected_standalone_sha = standalone_origin.get("sha256")
                if (
                    expected_standalone_sha
                    and standalone_sha != str(expected_standalone_sha).casefold()
                ):
                    raise ProcessingError("source_changed")
                standalone_doc = json.loads(standalone_bytes.decode("utf-8-sig"))
                if (
                    not isinstance(standalone_doc, dict)
                    or standalone_doc.get("schema")
                    != "aletheia-nexus/standalone-attachment-source/v1"
                    or str(standalone_doc.get("sha256") or "").casefold() != att_sha
                ):
                    raise ProcessingError("source_identity_mismatch")

        suffix = att_path.suffix.lower()
        view = (
            read_native_xlsx(att_path)
            if suffix == ".xlsx"
            else read_native_delimited(att_path)
        )
        note = format_native_table_evidence(view, filename=att_path.name)
        if (
            view.get("source_workbook_sha256") != att_sha
            or sha256_file(att_path) != att_sha
            or sha256_file(receipt_path) != receipt_sha
        ):
            raise ProcessingError("source_changed")
        if standalone_path is not None and standalone_sha is not None:
            if sha256_file(standalone_path) != standalone_sha:
                raise ProcessingError("source_changed")
        return {
            "id": attachment.get("id", "si_" + att_sha[:16]),
            "paper_id": paper_id,
            "role": role,
            "filename": att_path.name,
            "att_path": att_path,
            "receipt_path": receipt_path,
            "att_sha256": att_sha,
            "receipt_sha256": receipt_sha,
            "standalone_path": standalone_path,
            "standalone_sha256": standalone_sha,
            "parent_identity": parent_identity,
            "view": view,
            "note": note,
        }

    def _materials(
        self,
        ids,
        include_si=False,
        *,
        errors=None,
        _papers=None,
        _out_table_notices=None,
    ) -> list[dict]:
        materials = []
        seen = set()
        selected_ids = list(dict.fromkeys(ids))
        # A get() per selected row would repeatedly scan/hash the entire library.
        # Resolve this selection once, then validate only its chosen materials.
        by_id = (
            _papers
            if _papers is not None
            else {r["id"]: r for r in self.library.scan()["items"]}
        )
        for paper_id in selected_ids:
            paper = by_id.get(paper_id)
            if paper is None:
                if errors is not None:
                    errors.append(
                        {
                            "id": paper_id,
                            "paper_id": paper_id,
                            "status": "FAILED",
                            "error": "selected_paper_unavailable",
                            "reason": "选中文献已缺失或来源不再有效，请刷新文库",
                        }
                    )
                    continue
                raise ValueError(
                    "Selected paper is unavailable; refresh the library selection"
                )
            entries = [
                {
                    "id": paper_id,
                    "pdf": paper["pdf_path"],
                    "sidecar": paper["sidecar_path"],
                    "paper_id": paper_id,
                }
            ]
            tabular_attachments: list[dict] = []
            if include_si:
                for attachment in paper.get("attachments", []):
                    path = attachment.get("path", attachment.get("pdf_path"))
                    if not path:
                        continue
                    suffix = Path(path).suffix.lower()
                    role = attachment.get("role", "SUPPLEMENT")
                    if suffix == ".pdf" and role in {"SUPPLEMENT", "SI"}:
                        entries.append(
                            {
                                "id": attachment.get(
                                    "id", "si_" + str(attachment.get("sha256", ""))[:16]
                                ),
                                "pdf": path,
                                "sidecar": attachment.get("sidecar_path")
                                or str(acquisition_sidecar_path(path)),
                                "paper_id": paper_id,
                                "attachment_parent_id": attachment.get("parent_id"),
                                "attachment_parent_sha256": attachment.get(
                                    "parent_sha256"
                                ),
                            }
                        )
                    elif suffix in _TABULAR_SI_SUFFIXES and role in _TABULAR_SI_ROLES:
                        tabular_attachments.append(attachment)
            parent_identity = None
            parent_material = None
            for entry in entries:
                # Source paths are checked before hashes or source records are read.
                try:
                    pdf = self.app.path(entry["pdf"])
                    sidecar = self.app.path(entry["sidecar"])
                    source = self.app.check_document(
                        {"id": entry["id"], "pdf": str(pdf), "sidecar": str(sidecar)},
                        "direct",
                    )
                    if entry["id"] == paper_id:
                        if source.identity["document_role"] != "ARTICLE":
                            raise ProcessingError("source_identity_mismatch")
                        if re.fullmatch(r"paper_[a-f0-9]{24}", paper_id):
                            recorded_hash = (
                                paper.get("pdf_sha256") or source.identity["pdf_sha256"]
                            )
                            if (
                                recorded_hash.casefold()
                                != source.identity["pdf_sha256"]
                            ):
                                raise ProcessingError("source_identity_mismatch")
                            pair = (
                                recorded_hash
                                + ":"
                                + source.identity["acquisition_sidecar_sha256"]
                            )
                            if (
                                "paper_"
                                + hashlib.sha256(pair.encode()).hexdigest()[:24]
                                != paper_id
                            ):
                                raise ProcessingError("source_identity_mismatch")
                        parent_identity = source.identity
                    else:
                        parent = source.identity.get("parent") or {}
                        if (
                            parent_identity is None
                            or source.identity["document_role"] != "SUPPLEMENT"
                            or str(parent.get("pdf_sha256", "")).casefold()
                            != parent_identity["pdf_sha256"]
                            or parent.get("article_id") != parent_identity["article_id"]
                            or entry.get("attachment_parent_id") not in {None, paper_id}
                            or (
                                entry.get("attachment_parent_sha256") is not None
                                and str(entry["attachment_parent_sha256"]).casefold()
                                != parent_identity["pdf_sha256"]
                            )
                        ):
                            raise ProcessingError("source_identity_mismatch")
                except (OSError, ValueError, RuntimeError) as exc:
                    if errors is None:
                        raise
                    errors.append(
                        {
                            "id": entry["id"],
                            "paper_id": paper_id,
                            "status": "FAILED",
                            "title": paper.get("title_original")
                            or paper.get("title")
                            or "文献来源异常",
                            "document_role": "ARTICLE"
                            if entry["id"] == paper_id
                            else "SUPPLEMENT",
                            "original_pdf": entry["pdf"],
                            "error": self.app.error_code(exc),
                            "reason": str(exc)[:1000],
                        }
                    )
                    continue
                key = (
                    source.identity["pdf_sha256"]
                    + ":"
                    + source.identity["acquisition_sidecar_sha256"]
                )
                if key in seen:
                    continue
                seen.add(key)
                material = {
                    **entry,
                    "key": key,
                    "source": source,
                    # A selected scope already came from one library scan.
                    # Reuse its mutable metadata only within this preparation;
                    # scientific source and artifact checks remain independent.
                    "paper_metadata": paper.get("metadata") or {},
                }
                if entry["id"] == paper_id:
                    parent_material = material
                materials.append(material)
            if include_si and tabular_attachments and parent_identity is not None:
                seen_tabular: set[tuple[str, str]] = set()
                for tab_att in tabular_attachments:
                    raw_att_path = tab_att.get("path", tab_att.get("pdf_path")) or ""
                    att_name = Path(raw_att_path).name or "attachment"
                    try:
                        validated_tab = self._validate_tabular_attachment(
                            tab_att, paper_id, parent_identity
                        )
                    except NativeTableLimitError as exc:
                        notice = make_table_notice(
                            paper_id=paper_id,
                            source_id=paper_id,
                            attachment_id=tab_att.get(
                                "id", "si_" + str(tab_att.get("sha256", ""))[:16]
                            ),
                            filename=att_name,
                            attachment_sha256=tab_att.get("sha256"),
                            reason=(
                                exc.reason
                                if getattr(exc, "reason", None)
                                in {"max_cells_exceeded", "max_bytes_exceeded"}
                                else (
                                    "max_cells_exceeded"
                                    if "max_cells" in str(exc)
                                    else "max_bytes_exceeded"
                                )
                            ),
                            available_sheets=exc.available_sheets,
                            detail=str(exc),
                        )
                        if _out_table_notices is not None:
                            _out_table_notices.append(notice)
                        if parent_material is not None:
                            parent_material.setdefault(
                                "tabular_table_notices", []
                            ).append(notice)
                        continue
                    except (OSError, ValueError, RuntimeError) as exc:
                        if errors is None:
                            raise
                        errors.append(
                            {
                                "id": tab_att.get(
                                    "id",
                                    "si_" + str(tab_att.get("sha256", ""))[:16],
                                ),
                                "paper_id": paper_id,
                                "status": "FAILED",
                                "title": paper.get("title_original")
                                or paper.get("title")
                                or "文献来源异常",
                                "document_role": tab_att.get("role", "SUPPLEMENT"),
                                "original_file": raw_att_path,
                                "error": self.app.error_code(exc),
                                "reason": str(exc)[:1000],
                            }
                        )
                        continue
                    tab_key = (
                        validated_tab["att_sha256"],
                        validated_tab["receipt_sha256"],
                    )
                    if tab_key in seen_tabular:
                        continue
                    seen_tabular.add(tab_key)
                    if parent_material is not None:
                        parent_material.setdefault("tabular_si", []).append(
                            validated_tab
                        )
        return materials

    def _snapshot(self, material: dict) -> dict:
        source = material["source"]
        pdf_target, sidecar_target = _snapshot_paths(
            self.workspace,
            source.identity["pdf_sha256"],
            source.identity["acquisition_sidecar_sha256"],
            windows=os.name == "nt",
        )
        pdf = self.app._copy_source_file(source.pdf, pdf_target)
        sidecar = self.app._copy_source_file(source.sidecar, sidecar_target)
        source.verify()
        return {"id": material["id"], "pdf": str(pdf), "sidecar": str(sidecar)}

    @staticmethod
    def parser_options() -> dict:
        return {
            **ParserConfig().as_dict(),
            "ocr": False,
            "ocr_languages": "eng",
            "ocr_dpi": 300,
            "image_ocr": "tesseract",
            "ocr_timeout_seconds": 120,
            "ocr_max_raster_pixels": 50_000_000,
            "new_version": False,
        }

    def _parse_configuration(self, options=None):
        options = {**self.parser_options(), **(options or {})}
        if set(options) - self.parser_options().keys():
            raise ValueError("Unsupported parsing option")
        config = ParserConfig(**{f.name: options[f.name] for f in fields(ParserConfig)})
        if type(options["ocr"]) is not bool or type(options["new_version"]) is not bool:
            raise ValueError("OCR and new_version must be booleans")
        if not re.fullmatch(
            r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*", options["ocr_languages"]
        ):
            raise ValueError("Invalid OCR language selection")
        backend = None
        if options["ocr"]:
            backend = AdaptiveOcrBackend(
                ocr_backends=(
                    TesseractOcrBackend(
                        TesseractOcrConfig(
                            languages=options["ocr_languages"],
                            dpi=options["ocr_dpi"],
                            image_ocr=options["image_ocr"],
                            timeout_seconds=options["ocr_timeout_seconds"],
                            max_raster_pixels=options["ocr_max_raster_pixels"],
                        )
                    ),
                )
            )
        return options, config, backend

    def parse(self, ids, options=None, *, context=None, include_si=True) -> dict:
        options, config, backend = self._parse_configuration(options)
        failures = []
        materials = self._materials(ids, include_si, errors=failures)
        rows = list(failures)
        total = len(materials) + len(failures)
        if context:
            for row in failures:
                context.record(
                    row["id"],
                    "FAILED",
                    **{k: v for k, v in row.items() if k not in {"id", "status"}},
                )
        for n, material in enumerate(materials):
            if context:
                context.checkpoint()
                context.progress(
                    n + len(failures), total, item=material["pdf"], stage="parse"
                )
                if context.should_skip(material["id"]):
                    rows.append({"id": material["id"], "status": "SKIPPED"})
                    context.record(
                        material["id"],
                        "SKIPPED",
                        title=material["source"].identity["title"],
                    )
                    continue
            try:
                prior = self.versions_for_key(material["key"])
                expected_version = content_parser.PARSER_VERSION
                expected_fp = content_parser.compute_execution_fingerprint(
                    config, backend
                )
                # Reuse only a source-checked matching-parameter, matching-parser-version
                # and matching-execution-fingerprint version. Explicit new_version creates
                # a new immutable file even if options and fingerprints match.
                matched_doc = None
                matched_diag = None
                if not options["new_version"]:
                    for candidate in reversed(prior):
                        if candidate.get("options") != options:
                            continue
                        if (
                            candidate.get("parser_version") is not None
                            and candidate.get("parser_version") != expected_version
                        ):
                            continue
                        if (
                            candidate.get("execution_fingerprint") is not None
                            and candidate.get("execution_fingerprint") != expected_fp
                        ):
                            continue
                        cand_doc = {**candidate["document"], "id": material["id"]}
                        try:
                            self.app.check_document(cand_doc, "parsed").verify()
                            cand_diag = self.app.get_parse_diagnostics(cand_doc)
                        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                            # Missing or corrupted derived artifact invalidates this
                            # cache entry; re-parse from the verified library source.
                            continue
                        parser_meta = cand_diag.get("parser") or {}
                        if (
                            parser_meta.get("version") == expected_version
                            and parser_meta.get("execution_fingerprint") == expected_fp
                            and parser_meta.get("configuration_fingerprint")
                            == config.fingerprint
                        ):
                            matched_doc = cand_doc
                            matched_diag = cand_diag
                            break
                if matched_doc is not None and matched_diag is not None:
                    document = matched_doc
                    diagnostics = matched_diag
                    reused = True
                else:
                    document = self._snapshot(material)
                    path = Path(document["pdf"]).parent / (
                        "parsed-" + uuid4().hex + ".parsed.json"
                    )
                    result = parse_document(
                        document["pdf"],
                        sidecar_path=document["sidecar"],
                        output_path=path,
                        config=config,
                        backend=backend,
                    )
                    document["artifact"] = str(path)
                    material["source"].verify()
                    diagnostics = {
                        "status": result.status,
                        **self.app.get_parse_diagnostics(document),
                    }
                    parser_meta = diagnostics.get("parser") or {}
                    self._remember(
                        material["key"],
                        document,
                        options=options,
                        parser_version=parser_meta.get("version"),
                        execution_fingerprint=parser_meta.get("execution_fingerprint"),
                    )
                    reused = False
                row = {
                    "id": material["id"],
                    "paper_id": material["paper_id"],
                    "title": material["source"].identity["title"],
                    "role": material["source"].identity["document_role"],
                    "document_role": material["source"].identity["document_role"],
                    "original_pdf": material["pdf"],
                    "document": document,
                    "reused": reused,
                    **diagnostics,
                }
                if row["status"] in {"PARSED", "PARTIAL"}:
                    self._activate(material["key"], document)
                if material["id"] == material["paper_id"]:
                    ocr_status, ocr_diagnostics = self.ocr_summary(diagnostics, options)
                    self.library.update_metadata(
                        material["paper_id"],
                        parse_status=row["status"],
                        parse_manual_review_required=bool(
                            (diagnostics.get("quality") or {}).get(
                                "manual_review_required", False
                            )
                        ),
                        artifact=document["artifact"],
                        parse_options=options,
                        ocr_status=ocr_status,
                        ocr_diagnostics=ocr_diagnostics,
                    )
            except Exception as exc:
                row = {
                    "id": material["id"],
                    "paper_id": material["paper_id"],
                    "status": "FAILED",
                    "title": material["source"].identity["title"],
                    "document_role": material["source"].identity["document_role"],
                    "original_pdf": material["pdf"],
                    "error": self.app.error_code(exc),
                    "detail": str(exc)[:1000],
                }
            rows.append(row)
            if context:
                context.record(
                    material["id"],
                    row["status"],
                    **{k: v for k, v in row.items() if k not in {"id", "status"}},
                )
        if context:
            context.progress(total, total, stage="PDF 解析结束")
        return {
            "status": "COMPLETED"
            if rows and all(r["status"] == "PARSED" for r in rows)
            else "PARTIAL",
            "items": rows,
            "network_access": False,
        }

    def versions_for_key(self, key):
        return deepcopy(self._index().get(key, []))

    def versions(self, paper_id, *, include_si=False):
        return [
            {
                "id": m["id"],
                "key": m["key"],
                "title": m["source"].identity["title"],
                "document_role": m["source"].identity["document_role"],
                "versions": self.versions_for_key(m["key"]),
                "active_artifact": self._active_versions().get(m["key"]),
            }
            for m in self._materials([paper_id], include_si)
        ]

    def select_version(self, paper_id, artifact, *, material_id=None):
        material_id = material_id or paper_id
        material = next(
            (m for m in self._materials([paper_id], True) if m["id"] == material_id),
            None,
        )
        if material is None:
            raise ValueError("Parsed version is outside this selected paper")
        version = next(
            (
                v
                for v in self.versions_for_key(material["key"])
                if v["document"]["artifact"] == artifact
            ),
            None,
        )
        if version is None:
            raise ValueError(
                "Unknown parsed version; select a recorded immutable artifact"
            )
        document = {**version["document"], "id": material["id"]}
        self.app.check_document(document, "parsed").verify()
        self._activate(material["key"], document)
        diagnostics = self.app.get_parse_diagnostics(document)
        if material_id == paper_id:
            ocr_status, ocr_diagnostics = self.ocr_summary(
                diagnostics, version["options"]
            )
            self.library.update_metadata(
                paper_id,
                parse_status=diagnostics["status"],
                parse_manual_review_required=bool(
                    (diagnostics.get("quality") or {}).get(
                        "manual_review_required", False
                    )
                ),
                artifact=artifact,
                parse_options=version["options"],
                ocr_status=ocr_status,
                ocr_diagnostics=ocr_diagnostics,
            )
        return {"document": document, "diagnostics": diagnostics}

    def prepare(
        self,
        ids,
        *,
        include_si=False,
        parse_missing=True,
        parse_options=None,
        context=None,
        _out_checked_sources=None,
        _search_snapshot=None,
        _out_selected_sources=None,
        _out_tabular_si=None,
    ) -> dict:
        documents, unparsed, table_notices = [], [], []
        # Defaults are captured by the submitting UI. They apply only when no
        # source-checked parsed version exists; preparing never replaces an old
        # artifact merely because a user's current defaults have changed.
        options, config, backend = self._parse_configuration(parse_options)
        materials = self._materials(
            ids,
            include_si,
            errors=unparsed,
            _papers=_search_snapshot["papers"]
            if _search_snapshot is not None
            else None,
            _out_table_notices=table_notices,
        )
        if _out_selected_sources is not None:
            _out_selected_sources.update(
                {
                    material["id"]: (
                        material["source"],
                        {k: material[k] for k in ("pdf", "sidecar")},
                    )
                    for material in materials
                }
            )
        if _out_tabular_si is not None:
            for material in materials:
                if material.get("tabular_si"):
                    _out_tabular_si[material["paper_id"]] = list(material["tabular_si"])
        # Freeze selection metadata once per preparation, rather than parsing
        # the whole JSON registry/index for every paper. Nothing is retained
        # across requests, and each selected PDF/sidecar/artifact still passes
        # the original gates and before/after source verification below.
        index = (
            (
                _search_snapshot["index"]
                if _search_snapshot is not None
                else self._index()
            )
            if materials
            else {}
        )
        active_versions = (
            (
                _search_snapshot["active"]
                if _search_snapshot is not None
                else self._active_versions()
            )
            if materials
            else {}
        )
        legacy_candidates = None

        def checked(document, expected_key):
            # Only the private search collector binds raw artifact bytes. Public
            # prepare results remain JSON; ordinary research preparation keeps
            # its existing behavior and source gates.
            before = (
                sha256_file(self.app.path(document["artifact"]))
                if _out_checked_sources is not None
                else None
            )
            source = self.app.check_document(document, "parsed")
            if before is None:
                source.verify()
            else:
                # The full gate just checked schema, source identity, role,
                # parent and corrections. Recheck its bound bytes and paths;
                # loading the same schema again cannot add identity evidence.
                self._query_verify(source, before)
            actual_key = (
                source.identity["pdf_sha256"]
                + ":"
                + source.identity["acquisition_sidecar_sha256"]
            )
            if actual_key != expected_key:
                raise ProcessingError("source_identity_mismatch")
            return source, before

        for n, material in enumerate(materials):
            if context:
                context.checkpoint()
                context.progress(
                    n, len(materials), stage="准备固定研究材料", item=material["id"]
                )
            versions = index.get(material["key"], [])
            found = None
            found_options = {}
            checked_source, artifact_hash = None, None
            active = active_versions.get(material["key"])
            ordered = sorted(
                reversed(versions), key=lambda v: v["document"]["artifact"] != active
            )
            for version in ordered:
                try:
                    checked_source, artifact_hash = checked(
                        version["document"], material["key"]
                    )
                except (OSError, ValueError, RuntimeError):
                    continue
                found = {**version["document"], "id": material["id"]}
                found_options = version["options"]
                break
            if found is None:
                # Discover established CLI artifacts without parsing anything.
                # This is done on explicit research/search, never on table render.
                if legacy_candidates is None:
                    from aletheia_nexus.content.artifact import ParsedArtifact

                    legacy_candidates = {}
                    for path in sorted(self.library.root.rglob("*.parsed.json")):
                        try:
                            path = self.app.path(path)
                            artifact = ParsedArtifact.load(path)
                            source = artifact.document["source"]
                            legacy_candidates.setdefault(
                                source["pdf_sha256"], []
                            ).append((artifact.document["created_at"], path))
                        except (OSError, ValueError, RuntimeError, KeyError):
                            continue
                fingerprint = material["source"].identity["pdf_sha256"]
                for _, candidate in sorted(
                    legacy_candidates.get(fingerprint, []), reverse=True
                ):
                    try:
                        candidate_config = self._snapshot(material)
                        candidate_config["artifact"] = str(candidate)
                        checked_source, artifact_hash = checked(
                            candidate_config, material["key"]
                        )
                        # Preserve legacy parsed bytes too. Explicit PDF/sidecar
                        # locators bind the copy; the legacy source is never edited.
                        copied = self.app._copy_source_file(
                            candidate,
                            Path(candidate_config["pdf"]).parent
                            / ("legacy-" + sha256_file(candidate) + ".parsed.json"),
                        )
                        copied_config = {**candidate_config, "artifact": str(copied)}
                        try:
                            copied_source, copied_hash = checked(
                                copied_config, material["key"]
                            )
                            candidate_config = copied_config
                            checked_source, artifact_hash = copied_source, copied_hash
                        except (OSError, ValueError, RuntimeError):
                            # Unusual relative locator layouts remain explicit and
                            # checked in-place; unsafe paths never gain permission.
                            pass
                    except (OSError, ValueError, RuntimeError, KeyError):
                        continue
                    found = candidate_config
                    self._remember(material["key"], found)
                    self._activate(material["key"], found)
                    break
            if found is None and parse_missing:
                # Workbench IDs include the source declaration, not just PDF
                # bytes. Two declared identities of identical bytes keep distinct
                # sidecars and task IDs without the CLI's paper.pdf-sidecar slot.
                try:
                    found = self._snapshot(material)
                    artifact = Path(found["pdf"]).parent / (
                        "parsed-" + uuid4().hex + ".parsed.json"
                    )
                    parse_document(
                        found["pdf"],
                        sidecar_path=found["sidecar"],
                        output_path=artifact,
                        config=config,
                        backend=backend,
                    )
                    found["artifact"] = str(artifact)
                    checked_source, artifact_hash = checked(found, material["key"])
                    self._remember(material["key"], found, options=options)
                    self._activate(material["key"], found)
                    found_options = options
                except (OSError, ValueError, RuntimeError):
                    found = None
            if found is None:
                unparsed.append(
                    {
                        "id": material["id"],
                        "paper_id": material["paper_id"],
                        "reason": "No usable parsed version",
                    }
                )
            else:
                if material["id"] == material["paper_id"]:
                    if material["paper_metadata"].get("artifact") != found["artifact"]:
                        diagnostics = self.app.get_parse_diagnostics(found)
                        ocr_status, ocr_diagnostics = self.ocr_summary(
                            diagnostics, found_options
                        )
                        self.library.update_metadata(
                            material["paper_id"],
                            parse_status=diagnostics["status"],
                            artifact=found["artifact"],
                            parse_options=found_options,
                            ocr_status=ocr_status,
                            ocr_diagnostics=ocr_diagnostics,
                        )
                doc_out = {**deepcopy(found), "_paper_id": material["paper_id"]}
                tabular_items = material.get("tabular_si", [])
                tabular_notes = [item["note"] for item in tabular_items]
                if tabular_notes:
                    doc_out["notes"] = [
                        *(doc_out.get("notes") or []),
                        *tabular_notes,
                    ]
                if include_si and tabular_items:
                    doc_out["tabular_sources"] = [
                        _build_tabular_source_entry(material, item)
                        for item in tabular_items
                    ]
                if include_si and material.get("tabular_table_notices"):
                    doc_out["table_notices"] = list(material["tabular_table_notices"])
                documents.append(doc_out)
                if _out_checked_sources is not None and checked_source is not None:
                    key = digest(self._clean_documents([doc_out])[0])
                    _out_checked_sources[key] = (
                        checked_source,
                        artifact_hash,
                        material["source"],
                        {k: material[k] for k in ("pdf", "sidecar")},
                    )
            if context:
                context.record(
                    material["id"],
                    "PREPARED" if found else "FAILED",
                    document=found,
                    title=material["source"].identity["title"],
                    role=material["source"].identity["document_role"],
                )
        self.last_table_notices = list(table_notices)
        return {
            "documents": documents,
            "unparsed": unparsed,
            "table_notices": table_notices,
        }

    @staticmethod
    def _clean_documents(documents):
        return [
            {k: v for k, v in d.items() if not k.startswith("_")} for d in documents
        ]

    def _query_verify(self, source, artifact_hash):
        """Recheck bytes fully validated by the native initial source gate.

        The raw artifact hash is bound before check_document. Identical bytes
        retain its schema and identity proof without reparsing the same JSON.
        Changed locators or bytes fail closed. Model execution never uses this
        private read-only search session.
        """
        for path, expected, code in (
            (source.pdf, source.identity["pdf_sha256"], "source_changed"),
            (
                source.sidecar,
                source.identity["acquisition_sidecar_sha256"],
                "source_changed",
            ),
            (source.artifact.path, artifact_hash, "parsed_artifact_changed"),
        ):
            if self.app.path(path) != path or sha256_file(path) != expected:
                raise ProcessingError(code)

    def _legacy_search_inventory(self):
        inventory = []
        for path in sorted(self.library.root.rglob("*.parsed.json")):
            try:
                fingerprint = sha256_file(self.app.path(path))
            except (OSError, ValueError, RuntimeError):
                fingerprint = "unavailable"
            inventory.append((str(path), fingerprint))
        return digest(inventory)

    def _search_snapshot(self, *, include_legacy=False):
        """Bind metadata selection to the exact bytes parsed for this request."""
        catalogue = self.library.scan()
        snapshots = {}
        hashes = {}
        for name, path in (("index", self.index_path), ("active", self.active_path)):
            if not path.exists():
                snapshots[name], hashes[name] = {}, None
                continue
            data = self.app.path(path).read_bytes()
            value = json.loads(data.decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("解析版本索引必须为 JSON 对象，请核对工作区记录")
            snapshots[name], hashes[name] = value, hashlib.sha256(data).hexdigest()
        tabular_digests: list[tuple[str, str, str | None, str | None, str | None]] = []
        for row in catalogue["items"]:
            for att in row.get("attachments") or []:
                raw_att_path = att.get("path") or att.get("pdf_path")
                if not raw_att_path:
                    continue
                suffix = Path(raw_att_path).suffix.lower()
                role = att.get("role", "SUPPLEMENT")
                if suffix not in _TABULAR_SI_SUFFIXES or role not in _TABULAR_SI_ROLES:
                    continue
                att_sha_live: str | None = None
                receipt_sha_live: str | None = None
                standalone_sha_live: str | None = None
                try:
                    ap = self._check_tabular_library_path(raw_att_path)
                    att_sha_live = sha256_file(ap)
                except (OSError, ValueError, RuntimeError):
                    att_sha_live = "unavailable"
                raw_src = att.get("source")
                rec_candidates: list[str | Path] = []
                if isinstance(raw_src, str) and raw_src.strip():
                    rec_candidates.append(raw_src)
                try:
                    rec_candidates.append(
                        find_json_path(
                            Path(raw_att_path).with_name(
                                Path(raw_att_path).name + ".attachment.json"
                            )
                        )
                    )
                except (OSError, ValueError):
                    pass
                for cand in rec_candidates:
                    try:
                        rp = self._check_tabular_library_path(cand)
                        rbytes = rp.read_bytes()
                        receipt_sha_live = hashlib.sha256(rbytes).hexdigest()
                        rdata = json.loads(rbytes.decode("utf-8-sig"))
                        if isinstance(rdata, dict) and isinstance(
                            rdata.get("standalone_origin"), dict
                        ):
                            srec = rdata["standalone_origin"].get("source_record")
                            if isinstance(srec, str) and srec.strip():
                                sp = self._check_tabular_library_path(srec)
                                standalone_sha_live = sha256_file(sp)
                        break
                    except (OSError, ValueError, RuntimeError):
                        receipt_sha_live = "unavailable"
                tabular_digests.append(
                    (
                        str(row["id"]),
                        str(raw_att_path),
                        att_sha_live,
                        receipt_sha_live,
                        standalone_sha_live,
                    )
                )
        return {
            **snapshots,
            "papers": {row["id"]: row for row in catalogue["items"]},
            "signature": digest({"catalogue": catalogue, **hashes}),
            "tabular_signature": digest(tabular_digests),
            "legacy_stamp": self._legacy_search_inventory() if include_legacy else None,
        }

    @staticmethod
    def _search_session_size(value):
        """Count the reachable Python graph once, before retaining one corpus."""
        import sys

        stack, seen, total = [value], set(), 0
        while stack:
            item = stack.pop()
            if id(item) in seen:
                continue
            seen.add(id(item))
            total += sys.getsizeof(item)
            if isinstance(item, dict):
                stack.extend(item.keys())
                stack.extend(item.values())
            elif isinstance(item, (list, tuple, set, frozenset)):
                stack.extend(item)
            elif isinstance(item, Path):
                stack.extend(item.parts)
            elif hasattr(item, "__dict__"):
                stack.append(vars(item))
        return total

    @staticmethod
    def _search_check_each(values, check):
        if len(values) < 32:
            for value in values:
                check(value)
            return
        # Fresh path resolution and streaming hashes release the GIL while
        # waiting for local file I/O. Keep only a small batch of futures live;
        # both validation phases still reread every bound file independently.
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="an-search") as pool:
            for start in range(0, len(values), 64):
                for _ in pool.map(check, values[start : start + 64]):
                    pass

    def _validate_search_session(self, session):
        def check_path(binding):
            requested, expected = binding
            if self.app.path(requested) != expected:
                raise ProcessingError("source_changed")

        def check_file(binding):
            path, expected, code = binding
            if sha256_file(path) != expected:
                raise ProcessingError(code)

        self._search_check_each(session["paths"], check_path)
        self._search_check_each(session["files"], check_file)
        for document, expected in session["documents"]:
            if digest(document) != expected:
                raise ProcessingError("parsed_artifact_changed")

    def _build_search_session(self, ids, include_si, snapshot):
        checked_sources = {}
        originals = {}
        tabular_by_paper: dict[str, list[dict]] = {}
        prepared = self.prepare(
            ids,
            include_si=include_si,
            parse_missing=False,
            _out_checked_sources=checked_sources,
            _search_snapshot=snapshot,
            _out_selected_sources=originals,
            _out_tabular_si=tabular_by_paper,
        )
        sources, entries = [], []
        document_bindings = []
        paths, files = {}, {}
        paper_ids = {}
        configs = {}
        configs_by_paper = {}
        failures = list(prepared["unparsed"])

        def bind_path(requested, expected=None):
            # Aliases are each retained, but repeated occurrences of the same
            # requested locator need only one construction-time binding. Every
            # distinct locator is freshly authorized before and after matching.
            requested = str(requested)
            if requested in paths:
                if expected is not None and paths[requested] != expected:
                    raise ProcessingError("source_changed")
                return
            resolved = self.app.path(requested)
            if expected is not None and resolved != expected:
                raise ProcessingError("source_changed")
            paths[requested] = resolved

        def bind_source(source, config, artifact_hash=None, document=None):
            for field, path, expected, code in (
                ("pdf", source.pdf, source.identity["pdf_sha256"], "source_changed"),
                (
                    "sidecar",
                    source.sidecar,
                    source.identity["acquisition_sidecar_sha256"],
                    "source_changed",
                ),
                (
                    "artifact",
                    source.artifact.path if source.artifact else None,
                    artifact_hash,
                    "parsed_artifact_changed",
                ),
            ):
                if path is None:
                    continue
                bind_path(path, path)
                if config.get(field):
                    bind_path(config[field], path)
                previous = files.setdefault(path, (expected, code))
                if previous[0] != expected:
                    raise ProcessingError("source_identity_mismatch")
            if document is not None:
                for locator in document["source"].get("locators", {}).values():
                    bind_path(source.artifact.path.parent / locator)

        for doc in prepared["documents"]:
            try:
                cached = checked_sources.get(digest(self._clean_documents([doc])[0]))
                if cached is None:
                    artifact_hash = sha256_file(self.app.path(doc["artifact"]))
                    source = self.app.check_document(doc, "parsed")
                    self._query_verify(source, artifact_hash)
                    original, origin_config = None, {}
                else:
                    source, artifact_hash, original, origin_config = cached
                sources.append(source)
                artifact_document = source.artifact.document
                bind_source(source, doc, artifact_hash, artifact_document)
                document_bindings.append((artifact_document, digest(artifact_document)))
                entries.append(
                    CorpusDocument(
                        source.artifact.path,
                        source.pdf,
                        source.artifact,
                        artifact_document,
                    )
                )
                paper_ids[artifact_document["artifact_id"]] = doc["_paper_id"]
                clean_doc = self._clean_documents([doc])[0]
                configs[artifact_document["artifact_id"]] = clean_doc
                configs_by_paper[doc["_paper_id"]] = clean_doc
            except (OSError, ValueError, RuntimeError) as exc:
                failures.append({"id": doc["id"], "reason": str(exc)[:500]})
        # Missing parsed versions still bind their actual, validated library
        # sources. A cached negative result cannot hide a later corrupted PDF.
        for original, origin_config in originals.values():
            bind_source(original, origin_config)
        tabular_items: list[dict] = []
        for paper_id, items in tabular_by_paper.items():
            parent_doc = configs_by_paper.get(paper_id)
            if parent_doc is None and paper_id in originals:
                parent_source, parent_origin = originals[paper_id]
                parent_doc = {
                    "id": paper_id,
                    "pdf": str(parent_source.pdf),
                    "sidecar": str(parent_source.sidecar),
                }
            for item in items:
                bind_path(item["att_path"], item["att_path"])
                bind_path(item["receipt_path"], item["receipt_path"])
                file_pairs = [
                    (item["att_path"], item["att_sha256"]),
                    (item["receipt_path"], item["receipt_sha256"]),
                ]
                if item.get("standalone_path") and item.get("standalone_sha256"):
                    bind_path(item["standalone_path"], item["standalone_path"])
                    file_pairs.append(
                        (item["standalone_path"], item["standalone_sha256"])
                    )
                for fpath, expected_sha in file_pairs:
                    previous = files.setdefault(fpath, (expected_sha, "source_changed"))
                    if previous[0] != expected_sha:
                        raise ProcessingError("source_identity_mismatch")
                tabular_items.append(
                    {
                        **item,
                        "parent_document": parent_doc,
                    }
                )
        # Legacy parsed artifacts can remain in the library while source PDFs
        # are snapshotted. A common ancestor supplies display-relative paths only.
        # Each explicit file has already passed the application path gate.

        corpus_root = (
            Path(
                os.path.commonpath(
                    [
                        str(p.parent)
                        for entry in entries
                        for p in (entry.pdf, entry.path)
                    ]
                )
            )
            if entries
            else self.workspace
        )
        return {
            "corpus": Corpus(corpus_root, entries, failures, []),
            "sources": sources,
            "paper_ids": paper_ids,
            "configs": configs,
            "tabular_si": tabular_items,
            "table_notices": list(prepared.get("table_notices") or []),
            "paths": list(paths.items()),
            "files": [
                (path, expected, code) for path, (expected, code) in files.items()
            ],
            "documents": document_bindings,
            # Negative discovery is reusable only while the raw legacy artifact
            # inventory is unchanged, including additions from an external CLI.
            "retainable": bool(originals)
            and all(row.get("reason") == "No usable parsed version" for row in failures)
            and len(checked_sources) == len(entries),
            "legacy_scan": bool(failures),
        }

    def search(
        self,
        query,
        ids=None,
        *,
        include_si=True,
        mode="and",
        exact=False,
        role=None,
        section_type=None,
        limit=50,
        offset=0,
        expected_snapshot=None,
        selection=None,
    ) -> dict:
        with self._search_lock, _pdf_validation_session():
            try:
                return self._search_page(
                    query,
                    ids,
                    include_si=include_si,
                    mode=mode,
                    exact=exact,
                    role=role,
                    section_type=section_type,
                    limit=limit,
                    offset=offset,
                    expected_snapshot=expected_snapshot,
                    selection=selection,
                )
            except BaseException:
                self._search_session = None
                raise

    def _search_page(
        self,
        query,
        ids,
        *,
        include_si,
        mode,
        exact,
        role,
        section_type,
        limit,
        offset,
        expected_snapshot,
        selection,
    ):
        if not 1 <= limit <= 500 or not 0 <= offset <= 100000:
            raise ValueError("Search page size/offset out of range")
        current = self._search_session
        snapshot = self._search_snapshot(
            include_legacy=current is None or current["legacy_scan"]
        )
        ids = list(snapshot["papers"]) if ids is None else list(dict.fromkeys(ids))
        key = (tuple(ids), bool(include_si))
        session = self._search_session
        # A newly invalid receipt can remove the attachment from the catalogue
        # before the previous search session gets its normal integrity check.
        if (
            session is not None
            and session["key"] == key
            and session["tabular_si"]
            and session["stamp"] != snapshot["signature"]
            and session.get("tabular_stamp") != snapshot["tabular_signature"]
        ):
            for item in session["tabular_si"]:
                for prefix in ("att", "receipt", "standalone"):
                    path = item.get(f"{prefix}_path")
                    expected = item.get(f"{prefix}_sha256")
                    if path and expected and Path(path).is_file():
                        if sha256_file(self.app.path(path)) != expected:
                            raise ProcessingError("source_changed")
        if session is not None and (
            session["key"] != key
            or session["stamp"] != snapshot["signature"]
            or (
                session["legacy_scan"]
                and session["legacy_stamp"] != snapshot["legacy_stamp"]
            )
        ):
            self._search_session = session = None
        if session is None:
            if snapshot["legacy_stamp"] is None:
                snapshot["legacy_stamp"] = self._legacy_search_inventory()
            session = self._build_search_session(ids, include_si, snapshot)
            session.update(
                key=key,
                stamp=snapshot["signature"],
                tabular_stamp=snapshot["tabular_signature"],
                legacy_stamp=snapshot["legacy_stamp"],
            )
            session["bytes"] = self._search_session_size(session)
        self._validate_search_session(session)
        if session.get("tabular_stamp") != snapshot["tabular_signature"]:
            self._search_session = None
            if snapshot["legacy_stamp"] is None:
                snapshot["legacy_stamp"] = self._legacy_search_inventory()
            session = self._build_search_session(ids, include_si, snapshot)
            session.update(
                key=key,
                stamp=snapshot["signature"],
                tabular_stamp=snapshot["tabular_signature"],
                legacy_stamp=snapshot["legacy_stamp"],
            )
            session["bytes"] = self._search_session_size(session)
            self._validate_search_session(session)
        corpus = session["corpus"]
        report = search_corpus(
            corpus,
            query,
            mode=mode,
            exact=exact,
            role=role,
            section_type=section_type,
            limit=None,
        )
        self._validate_search_session(session)
        # Read again, but never adopt a new signature as the old corpus baseline.
        # A/B/A version races cannot publish B under A: prepare consumed the same
        # parsed bytes carried by snapshot, and only A can authorize retention.
        after = self._search_snapshot(include_legacy=session["legacy_scan"])
        stable = after["signature"] == snapshot["signature"] and (
            not session["legacy_scan"]
            or after["legacy_stamp"] == session["legacy_stamp"]
        )
        if (
            stable
            and session["retainable"]
            and session["bytes"] <= self._search_cache_max_bytes
            and not self._search_cache_closed
        ):
            self._search_session = session
        else:
            self._search_session = None
        pdf_hits = report["hits"]
        for hit in pdf_hits:
            hit["paper_id"] = session["paper_ids"][hit["parsed_artifact_id"]]
        tables = session.get("tabular_si") or []
        table_hits = (
            self._search_tabular_items(
                tables,
                query,
                mode=mode,
                exact=exact,
                role=role,
                section_type=section_type,
            )
            if include_si
            else []
        )
        # Stable sort preserves corpus tie breaks (including deferred context
        # and OCR duplicates). Never truncate the PDF side before the merge.
        ranked = pdf_hits
        if table_hits:
            table_hits.sort(key=lambda h: h["id"])
            ranked = sorted(
                [*pdf_hits, *table_hits],
                key=lambda h: (h.get("deferred", False), -float(h["score"])),
            )
        notices = (
            list(session.get("table_notices") or [])
            if (include_si and role != "ARTICLE" and not section_type)
            else []
        )
        snapshot_id = digest(
            {
                "query": report["query"],
                "papers": ids,
                "include_si": bool(include_si),
                "catalogue": snapshot["signature"],
                "tables": snapshot["tabular_signature"] if include_si else None,
                "coverage": report["coverage"],
                "notices": notices,
                "hits": [h["id"] for h in ranked],
            }
        )
        if expected_snapshot is not None and (
            snapshot_id != expected_snapshot
            or not stable
            or (
                include_si
                and snapshot["tabular_signature"] != after["tabular_signature"]
            )
        ):
            raise ValueError("文库、解析版本或检索范围已变化，请重新检索。")
        if selection is None:
            page = ranked[offset : offset + limit]
        elif not expected_snapshot:
            raise ValueError("批量选择需要有效的检索快照，请重新检索。")
        elif selection == "all":
            page = ranked
        else:
            wanted = set(selection)
            page = [h for h in ranked if h["id"] in wanted]
            if not wanted or len(page) != len(wanted):
                raise ValueError("所选证据已变化，请重新检索。")

        visible_pdf = [h for h in page if not h.get("tabular_si")]
        if selection is None:
            attach_review_locations(corpus, {**report, "hits": visible_pdf})
        for hit in visible_pdf:
            hit.pop("deferred", None)
            hit.update(
                pdf=str(corpus.root / hit["pdf"]),
                artifact=str(corpus.root / hit["artifact"]),
                document=session["configs"][hit["parsed_artifact_id"]],
            )
        if notices:
            report["table_notices"] = notices
        if include_si:
            report["search_scope"]["searched_tabular_attachments"] = (
                len(tables) if role != "ARTICLE" and not section_type else 0
            )
        report.update(
            snapshot_id=snapshot_id,
            total_hits=len(ranked),
            total_paper_count=len({h["paper_id"] for h in ranked}),
            tabular_hit_count=len(table_hits),
            returned_hits=len(page),
            limit=limit,
            offset=offset,
            paper_count=len({h["paper_id"] for h in page}),
            hits=[
                {**h, "number": n}
                for n, h in enumerate(page, 1 if selection is not None else offset + 1)
            ],
            network_access=False,
            interpretation="关键词命中只表示字面匹配；未命中不表示未报告，解析状态不表示科学准确率。",
        )
        # Never expose aliases to a retained corpus or session.
        return deepcopy(report)

    @staticmethod
    def _search_tabular_items(
        tabular_items: list[dict],
        query: str,
        *,
        mode: str,
        exact: bool,
        role: str | None,
        section_type: str | None,
    ) -> list[dict]:
        if not tabular_items or section_type or role not in {None, "SUPPLEMENT"}:
            return []
        terms = query_terms(query, exact=exact)
        hits: list[dict] = []
        for item in tabular_items:
            view = item["view"]
            filename = item["filename"]
            att_sha = item["att_sha256"]
            paper_id = item["paper_id"]
            parent_doc = item.get("parent_document") or {}
            parent_identity = item["parent_identity"]
            for sheet in view.get("sheets", []):
                sheet_name = sheet["sheet"]
                for row in sheet.get("rows", []):
                    row_num = row["row"]
                    _, row_cells, row_text = _extract_tabular_row(row, sheet_name)
                    if not row_cells:
                        continue
                    score = match_score(row_text, terms, mode=mode)
                    if score is None:
                        continue
                    matched_cells = [
                        c
                        for c in row_cells
                        if match_score(c["display"], terms, mode="or") is not None
                    ] or row_cells
                    matched_coords = [c["coordinate"] for c in matched_cells]
                    hit_id = _tabular_hit_id(
                        paper_id,
                        item["id"],
                        att_sha,
                        item["receipt_sha256"],
                        sheet_name,
                        row_num,
                    )
                    hits.append(
                        {
                            "id": hit_id,
                            "paper_id": paper_id,
                            "role": "SUPPLEMENT",
                            "kind": "tabular_row",
                            "unit_id": f"{sheet_name}:row:{row_num}",
                            "sheet": sheet_name,
                            "row": row_num,
                            "coordinate": matched_coords[0],
                            "coordinates": matched_coords,
                            "cells": [
                                {
                                    "coordinate": c["coordinate"],
                                    "sheet": sheet_name,
                                    "cell": c["cell"],
                                    "literal": ""
                                    if c["literal"] is None
                                    else c["literal"],
                                    "formula": c["formula"],
                                    "cached_value": c["cached_value"],
                                    "cache_state": c["cache_state"],
                                }
                                for c in matched_cells
                            ],
                            "text": f"[{filename}] {row_text}",
                            "pages": [1],
                            "page": 1,
                            "score": score,
                            "reading_role": "primary",
                            "interpretation_status": "not-interpreted",
                            "uncertain": False,
                            "evidence": [
                                {"page": 1, "sheet": sheet_name, "coordinate": coord}
                                for coord in matched_coords
                            ],
                            "source": {
                                "title": f"{parent_identity.get('title') or ''} [{filename}]".strip(),
                                "doi": parent_identity.get("doi"),
                                "document_role": "SUPPLEMENT",
                                "pdf_sha256": att_sha,
                                "parent": {
                                    "pdf_sha256": parent_identity["pdf_sha256"],
                                    "acquisition_sidecar_sha256": parent_identity[
                                        "acquisition_sidecar_sha256"
                                    ],
                                    "article_id": parent_identity["article_id"],
                                },
                            },
                            "pdf": str(parent_doc.get("pdf") or item["att_path"]),
                            "artifact": str(
                                parent_doc.get("artifact") or item["att_path"]
                            ),
                            "document": parent_doc,
                            "tabular_si": {
                                "attachment_id": item["id"],
                                "filename": filename,
                                "role": item["role"],
                                "path": str(item["att_path"]),
                                "receipt_path": str(item["receipt_path"]),
                                "sha256": att_sha,
                                "receipt_sha256": item["receipt_sha256"],
                                "parent_pdf_sha256": parent_identity["pdf_sha256"],
                                "parent_sidecar_sha256": parent_identity[
                                    "acquisition_sidecar_sha256"
                                ],
                                "parent_article_id": parent_identity.get("article_id"),
                                **(
                                    {
                                        "standalone_path": str(item["standalone_path"]),
                                        "standalone_sha256": item["standalone_sha256"],
                                    }
                                    if item.get("standalone_path")
                                    and item.get("standalone_sha256")
                                    else {}
                                ),
                                "paper_id": paper_id,
                                "sheet": sheet_name,
                                "row": row_num,
                                "coordinate": matched_coords[0],
                                "coordinates": matched_coords,
                            },
                        }
                    )
        return hits

    def local_plan(
        self,
        goal,
        ids,
        *,
        include_si=False,
        fields=None,
        model=None,
        budget=None,
        mode="local",
        task_type="extract",
        parse_options=None,
        context=None,
    ) -> dict:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("请先输入科研目标")
        prepared = self.prepare(
            ids, include_si=include_si, parse_options=parse_options, context=context
        )
        self.last_table_notices = list(prepared.get("table_notices") or [])
        if prepared["unparsed"] or not prepared["documents"]:
            raise ValueError("Selected materials contain unparsed/failed sources")
        documents = self._clean_documents(prepared["documents"])
        return validate_task(
            {
                "schema": TASK_SCHEMA,
                "id": "ui_" + uuid4().hex[:12],
                "type": task_type,
                "objective": goal,
                "documents": documents,
                "fields": fields
                or [
                    {
                        "id": "finding",
                        "label": "研究内容",
                        "type": "string",
                        "description": goal,
                    }
                ],
                "mode": mode,
                "allow_remote": mode != "local",
                "model": deepcopy(model or DEFAULT_MODEL),
                "budget": {
                    "max_calls": 10,
                    "max_cost": 2,
                    "max_supplement_rounds": 0,
                    **(budget or {}),
                },
            }
        )

    def plan(
        self,
        goal,
        ids,
        *,
        include_si=False,
        consent=False,
        model=None,
        max_cost=2,
        max_calls=10,
        planning_max_cost=0.5,
        budget=None,
        parse_options=None,
        context=None,
        transport=None,
        consent_grant=None,
    ) -> dict:
        if not consent:
            raise ProcessingError("explicit_planning_consent_required")
        if consent_grant is not None:
            plan_fp = research_plan_fingerprint(
                goal,
                ids,
                include_si=bool(include_si),
                planning_max_cost=float(planning_max_cost),
                max_cost=float(max_cost),
                max_calls=int(max_calls),
                model=model or {},
                budget=budget or {},
            )
            try:
                consume_consent_grant(
                    consent_grant,
                    action_kind="research_plan",
                    fingerprint=plan_fp,
                )
            except ConsentError as exc:
                raise ProcessingError(exc.code) from None
        prepared = self.prepare(
            ids, include_si=include_si, parse_options=parse_options, context=context
        )
        self.last_table_notices = list(prepared.get("table_notices") or [])
        if prepared["unparsed"]:
            raise ValueError("Resolve unavailable selected materials before planning")
        request = planning_request(
            self.app,
            goal,
            self._clean_documents(prepared["documents"]),
            model=model,
            max_cost=max_cost,
            max_calls=max_calls,
            planning_max_cost=planning_max_cost,
        )
        # Planning consent covers metadata only. Extra source pages require a
        # fresh, explicit content authorization in the execution UI.
        request["research_budget"]["max_supplement_rounds"] = 0
        if budget is not None:
            template = validate_task(
                {
                    "schema": TASK_SCHEMA,
                    "id": "planning_limits",
                    "type": "extract",
                    "objective": goal,
                    "documents": request["documents"],
                    "mode": "hybrid",
                    "allow_remote": True,
                    "fields": [
                        {"id": "check", "type": "string", "description": "预算契约检查"}
                    ],
                    "model": request["model"],
                    "budget": {
                        **request["research_budget"],
                        **budget,
                        "max_supplement_rounds": 0,
                    },
                }
            )
            request["research_budget"] = template["budget"]

        def planning_progress(snapshot):
            if context is None:
                return
            calls = snapshot["calls"]
            details = {
                "planning_run_id": snapshot["run_id"],
                "planning_directory": snapshot["run_directory"],
                "planning_manifest": snapshot["manifest_file"],
                "planning_status": snapshot["status"],
                "planning_model": snapshot["model"],
                "planning_calls": calls,
                "planning_usage": snapshot["usage"],
                "planning_budget": snapshot["planning_budget"],
                "planning_task_file": snapshot["task_file"],
                "billing_uncertain": any(
                    c.get("estimated_cost") is None for c in calls
                ),
            }
            context.progress(
                len(calls),
                snapshot["planning_budget"]["max_calls"],
                item="自然语言科研规划（仅文献元数据）",
                stage="自然语言科研规划",
                **details,
            )
            context.record(
                "planning:" + snapshot["run_id"], snapshot["status"], **details
            )
            # A failed call is a safe boundary before any separately charged
            # retry; an in-flight request is never represented as withdrawn.
            if not calls or snapshot["status"] == "FAILED":
                context.checkpoint()

        if context:
            context.checkpoint()
        token = self.app.authorize("plan", request)
        result = draft_task(
            self.app,
            request,
            authorization=token,
            transport=transport,
            progress=planning_progress,
        )
        # A repaired draft can contain a failed, charged call in its ledger.
        # Successful native validation still completes this planning operation.
        return {
            **result,
            "status": "COMPLETED",
            "table_notices": list(prepared.get("table_notices") or []),
        }

    def execute(
        self,
        task,
        *,
        consent=False,
        allow_extra_pages=False,
        context=None,
        provider=None,
        consent_grant=None,
        extra_pages_grant=None,
        scope_binding=None,
    ) -> dict:
        checked = self.validate_plan(task)
        task = checked["task"]
        if scope_binding is not None:
            self._verify_scope_binding(checked, scope_binding)
        self.verify_task_materials(
            checked,
            include_si=(
                bool(scope_binding["include_si"])
                if isinstance(scope_binding, dict) and "include_si" in scope_binding
                else None
            ),
        )
        if task["mode"] == "local" and task.get("allow_remote"):
            raise ProcessingError("authorization_expired_or_changed")
        owners = material_groups(checked["documents"])
        groups_total = len(set(owners.values()))
        material_count = len(checked["documents"])
        if task["mode"] != "local" and not consent:
            raise ProcessingError("explicit_research_consent_required")
        if type(allow_extra_pages) is not bool:
            raise ValueError("额外页授权必须由本次明确勾选")
        if (
            task["mode"] != "local"
            and task["budget"]["max_supplement_rounds"] > 0
            and not allow_extra_pages
        ):
            raise ProcessingError("explicit_supplement_page_consent_required")
        if task["mode"] != "local":
            exec_fp = research_execute_fingerprint(
                checked["task_fingerprint"],
                scope_digest=(
                    scope_binding.get("scope_digest")
                    if isinstance(scope_binding, dict)
                    else None
                ),
                model=task.get("model"),
                budget=task.get("budget"),
            )
            if consent_grant is not None:
                try:
                    consume_consent_grant(
                        consent_grant,
                        action_kind="research_execute",
                        fingerprint=exec_fp,
                    )
                except ConsentError as exc:
                    raise ProcessingError(exc.code) from None
            if (
                task["budget"]["max_supplement_rounds"] > 0
                and extra_pages_grant is not None
            ):
                try:
                    consume_consent_grant(
                        extra_pages_grant,
                        action_kind="extra_pages",
                        fingerprint=exec_fp,
                    )
                except ConsentError as exc:
                    raise ProcessingError(exc.code) from None
        if context:
            context.checkpoint()
            context.progress(
                0,
                material_count if task["mode"] == "local" else groups_total,
                stage="research",
                task_fingerprint=checked["task_fingerprint"],
                material_count=material_count,
                group_count=groups_total,
            )
        token = self.app.authorize("execute", task) if task["mode"] != "local" else None
        self.app.current.context = context
        self.app.current.cancelled_at_boundary = False
        self.app.current.progress_count = 0
        self.app.current.progress_total = groups_total
        before = set((self.workspace / "research" / "runs").glob("*/manifest.json"))

        def started(receipt):
            self.live.register(
                receipt,
                checked,
                before,
                workbench_job_id=getattr(context, "job_id", None) if context else None,
            )
            if context:
                context.progress(
                    0,
                    material_count if task["mode"] == "local" else groups_total,
                    stage="research",
                    native_job_id=receipt["job_id"],
                    material_count=material_count,
                    group_count=groups_total,
                )
                context.checkpoint()

        self.app.current.on_start = started
        try:
            receipt = self.app.execute_research_task(
                task, authorization=token, background=False, provider=provider
            )
            if self.app.current.cancelled_at_boundary:
                # The original app records an exception from its document callback
                # as FAILED. Preserve that diagnostic verbatim while exposing the
                # explicit workbench cancellation at the completed-paper boundary.
                runs = []
                outputs = []
                for path in (
                    set((self.workspace / "research" / "runs").glob("*/manifest.json"))
                    - before
                ):
                    manifest = read_json(path)
                    if manifest.get("task_fingerprint") == checked["task_fingerprint"]:
                        runs.append(
                            {
                                "manifest": str(path),
                                "status": manifest["status"],
                                "usage": manifest.get("usage"),
                                "items": manifest.get("items", []),
                            }
                        )
                        outputs.extend(
                            str(p) for p in path.parent.glob("*.result.json")
                        )
                cancelled = {
                    "status": "CANCELLED",
                    "native_receipt": receipt,
                    "native_runs": runs,
                    "outputs": outputs,
                    "interruption_point": "completed_paper_boundary",
                    "notice": "已完成的调用与结果保留；取消只停止后续调度，不撤回已经完成或可能计费的请求。",
                }
                return self._record_research_associations(
                    checked, cancelled, allow_extra_pages=allow_extra_pages
                )
            return self._record_research_associations(
                checked, receipt, allow_extra_pages=allow_extra_pages
            )
        finally:
            self.app.current.context = None
            self.app.current.on_start = None

    def live_run(self, job_id):
        return self.live.get(job_id)

    def history(self):
        return self.app.list_research_runs(limit=100)["runs"]

    def results(self) -> list[dict]:
        paths = [
            *(self.workspace / "research" / "runs").glob("**/*.result.json"),
            *(self.workspace / "revisions").glob("*/result.json"),
        ]
        rows = []
        for path in sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                value = self.app.read_research_result(str(path))
                titles = list(
                    dict.fromkeys(
                        d["identity"]["title"]
                        for d in value["sources"]
                        if d["identity"].get("document_role") == "ARTICLE"
                    )
                )
                rows.append(
                    {
                        "path": str(path),
                        "id": value["artifact_id"],
                        "objective": value["task"]["objective"],
                        "title": " / ".join(titles) or value["task"]["objective"],
                        "run": path.parent.name,
                        "records": len(value["response"].get("records", [])),
                        "claims": len(value["response"].get("claims", [])),
                        "comparison": value["comparison"],
                        "paper_count": sum(
                            d["identity"].get("document_role") == "ARTICLE"
                            for d in value["sources"]
                        ),
                        "revisions": len(value["history"]),
                        "validation": value["validation"],
                    }
                )
            except (OSError, ValueError, RuntimeError):
                continue
        return rows

    def read_result(self, path):
        return self.app.read_research_result(path)

    def result_material_papers(self, result_path):
        value = read_json(self.app.path(result_path))
        verify_result(value)
        current = self.library_source_map()
        return {
            d["id"]: current.get(
                (d["source"]["pdf_sha256"], d["source"]["acquisition_sidecar_sha256"])
            )
            for d in value["package"]["documents"]
        }

    def supplement_task(self, result_path, request_index, *, context=None):
        """Make a new, unapproved plan from a saved material request and current SI.

        The parent result and its fixed sources remain untouched. Only explicitly
        associated current PDF SI can join; no parent is inferred from a filename.
        """
        parent = read_json(self.app.path(result_path))
        verify_result(parent)
        requests = parent["response"].get("requests", [])
        if type(request_index) is not int or not 0 <= request_index < len(requests):
            raise ValueError("请选择当前结果中真实存在的材料请求")
        request = requests[request_index]
        mapping = self.result_material_papers(result_path)
        paper_id = mapping.get(request["source_id"])
        if paper_id is None:
            raise ValueError(
                "请求所属论文不在当前文库，先导入保留原来源的正文后再补充材料"
            )
        prepared = self.prepare([paper_id], include_si=True, context=context)
        if prepared["unparsed"]:
            raise ValueError("关联补充材料未能完成解析，请先在解析窗口处理失败项")
        task = deepcopy(parent["task"])
        task["id"] = "ui_" + uuid4().hex[:12]
        documents = deepcopy(task["documents"])
        existing = {}
        added = 0
        for document in documents:
            source = self.app.check_document(
                document, "parsed" if document.get("artifact") else "direct"
            )
            existing[
                (
                    source.identity["pdf_sha256"],
                    source.identity["acquisition_sidecar_sha256"],
                )
            ] = document
        for candidate in self._clean_documents(prepared["documents"]):
            source = self.app.check_document(candidate, "parsed")
            key = (
                source.identity["pdf_sha256"],
                source.identity["acquisition_sidecar_sha256"],
            )
            if key not in existing and source.identity["document_role"] == "SUPPLEMENT":
                if candidate["id"] in {d["id"] for d in documents}:
                    candidate["id"] += "_" + uuid4().hex[:6]
                documents.append(candidate)
                existing[key] = candidate
                added += 1
        # Requested physical pages become explicit image pages in the new plan.
        # This does not authorize additional adaptive requests beyond those pages.
        target = next(d for d in documents if d["id"] == request["source_id"])
        supplied_images = {
            i["page"]
            for i in parent["package"].get("images", [])
            if i.get("source_id") == request["source_id"]
        }
        if not added and not (set(request.get("pages", [])) - supplied_images):
            raise ValueError(
                "尚无新增的关联PDF SI或未读原页；请先补齐材料，已有结果不会被重复当作材料已补充"
            )
        if request.get("pages"):
            target["image_pages"] = sorted(
                set(target.get("image_pages", [])) | set(request["pages"])
            )
        task.update(documents=documents, mode="hybrid", allow_remote=True)
        task["budget"]["max_supplement_rounds"] = 0
        checked = self.validate_plan(task)
        return {
            "task": checked["task"],
            "plan": checked["plan"],
            "parent_result_id": parent["artifact_id"],
            "request": deepcopy(request),
            "network_access": False,
            "authorization_required": True,
        }

    def _resolve_tabular_attachment_on_disk(
        self, ts: dict, parent_pdf_sha256: str
    ) -> tuple[bool, str, Path | None, Path | None, bool]:
        """Verify tabular attachment + receipt on disk, resolving post-rename moves via library."""
        att_sha = str(ts.get("attachment_sha256") or "").casefold()
        receipt_sha = (
            str(ts["receipt_sha256"]).casefold() if ts.get("receipt_sha256") else None
        )
        raw_path = ts.get("path")
        raw_receipt = ts.get("receipt_path")

        def verify_pair(
            cand_att: Path, cand_receipt: Path | None, *, via_rename: bool
        ) -> tuple[bool, str, Path | None, Path | None, bool]:
            if att_sha and sha256_file(cand_att) != att_sha:
                return False, "sha256_mismatch", cand_att, cand_receipt, via_rename
            if cand_receipt is None:
                cand_receipt = find_json_path(
                    cand_att.with_name(cand_att.name + ".attachment.json")
                )
            try:
                checked_receipt = self._check_tabular_library_path(cand_receipt)
            except FileNotFoundError:
                return False, "missing_receipt", cand_att, None, via_rename
            except (OSError, ValueError, ProcessingError):
                return False, "sha256_mismatch", cand_att, None, via_rename
            if receipt_sha and sha256_file(checked_receipt) != receipt_sha:
                return False, "sha256_mismatch", cand_att, checked_receipt, via_rename
            try:
                rec_data = json.loads(checked_receipt.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                return False, "sha256_mismatch", cand_att, checked_receipt, via_rename
            if not isinstance(rec_data, dict):
                return False, "sha256_mismatch", cand_att, checked_receipt, via_rename
            if att_sha and str(rec_data.get("sha256") or "").casefold() != att_sha:
                return False, "sha256_mismatch", cand_att, checked_receipt, via_rename
            if parent_pdf_sha256 and rec_data.get("schema") in {
                "aletheia-nexus/local-attachment/v1",
                "aletheia-nexus/attachment-source/v1",
            }:
                rec_parent = rec_data.get("parent")
                if (
                    not isinstance(rec_parent, dict)
                    or str(rec_parent.get("pdf_sha256") or "").casefold()
                    != parent_pdf_sha256.casefold()
                ):
                    return (
                        False,
                        "sha256_mismatch",
                        cand_att,
                        checked_receipt,
                        via_rename,
                    )
            standalone_origin = rec_data.get("standalone_origin")
            if isinstance(standalone_origin, dict) and standalone_origin.get(
                "source_record"
            ):
                try:
                    sp = self._check_tabular_library_path(
                        standalone_origin["source_record"]
                    )
                    if (
                        standalone_origin.get("sha256")
                        and sha256_file(sp)
                        != str(standalone_origin["sha256"]).casefold()
                    ):
                        return (
                            False,
                            "sha256_mismatch",
                            cand_att,
                            checked_receipt,
                            via_rename,
                        )
                except (OSError, ValueError, ProcessingError):
                    return (
                        False,
                        "sha256_mismatch",
                        cand_att,
                        checked_receipt,
                        via_rename,
                    )
            return True, "verified", cand_att, checked_receipt, via_rename

        if raw_path:
            try:
                checked_att = self._check_tabular_library_path(raw_path)
                checked_rec: Path | None = None
                if raw_receipt:
                    try:
                        checked_rec = self._check_tabular_library_path(raw_receipt)
                    except FileNotFoundError:
                        checked_rec = None
                return verify_pair(checked_att, checked_rec, via_rename=False)
            except FileNotFoundError:
                pass
            except (OSError, ValueError, ProcessingError):
                return False, "sha256_mismatch", None, None, False

        if att_sha or ts.get("attachment_id") or receipt_sha:
            expected_id = str(ts.get("attachment_id") or "")
            expected_name = (
                Path(raw_path).name
                if raw_path
                else str(ts.get("attachment_filename") or "")
            )
            fallback_mismatch: (
                tuple[bool, str, Path | None, Path | None, bool] | None
            ) = None
            try:
                papers = self.library.scan()["items"]
            except (OSError, ValueError, RuntimeError):
                papers = []
            for paper in papers:
                if (
                    parent_pdf_sha256
                    and str(paper.get("pdf_sha256") or "").casefold()
                    != parent_pdf_sha256.casefold()
                ):
                    continue
                for att in paper.get("attachments") or []:
                    cand_raw = att.get("path") or att.get("pdf_path")
                    if not cand_raw:
                        continue
                    try:
                        cand_att = self._check_tabular_library_path(cand_raw)
                        cand_rec_raw = att.get("source")
                        cand_rec = (
                            self._check_tabular_library_path(cand_rec_raw)
                            if cand_rec_raw
                            else None
                        )
                    except (OSError, ValueError, ProcessingError):
                        continue
                    exact_sha = bool(
                        att_sha and str(att.get("sha256") or "").casefold() == att_sha
                    )
                    id_match = bool(
                        expected_id and str(att.get("id") or "") == expected_id
                    )
                    receipt_match = bool(
                        receipt_sha
                        and cand_rec is not None
                        and sha256_file(cand_rec) == receipt_sha
                    )
                    name_match = bool(expected_name and cand_att.name == expected_name)
                    if not (exact_sha or id_match or receipt_match or name_match):
                        continue
                    ok, status, p_att, p_rec, via = verify_pair(
                        cand_att, cand_rec, via_rename=True
                    )
                    if ok:
                        return ok, status, p_att, p_rec, via
                    if fallback_mismatch is None:
                        fallback_mismatch = (ok, status, p_att, p_rec, via)
            if fallback_mismatch is not None:
                return fallback_mismatch
        return False, "missing", None, None, False

    def _select_tabular_source_for_citation(
        self, entry: dict, citation: dict, tab_sources: list[dict]
    ) -> tuple[dict | None, dict | None]:
        parsed = _parse_tabular_citation(citation, entry, tab_sources) or {}
        req_id = citation.get("attachment_id") or parsed.get("attachment_id")
        req_sha = (
            str(
                citation.get("attachment_sha256")
                or parsed.get("attachment_sha256")
                or ""
            ).casefold()
            or None
        )
        file_hint = citation.get("attachment_filename") or parsed.get("file_hint")
        sheet = citation.get("sheet") or parsed.get("sheet")
        cell = citation.get("cell") or parsed.get("cell")
        cell_ref = f"{sheet}!{cell}" if sheet and cell else None

        candidates = list(tab_sources)
        if req_id:
            by_id = [ts for ts in candidates if ts.get("attachment_id") == req_id]
            candidates = by_id if by_id else []
        if req_sha and candidates:
            by_sha = [
                ts
                for ts in candidates
                if str(ts.get("attachment_sha256") or "").casefold() == req_sha
            ]
            candidates = by_sha if by_sha else []
        if file_hint and candidates:
            by_file = [
                ts
                for ts in candidates
                if ts.get("attachment_filename") == file_hint
                or Path(str(ts.get("attachment_filename") or "")).stem == file_hint
                or str(ts.get("attachment_filename") or "").casefold()
                == str(file_hint).casefold()
                or Path(str(ts.get("attachment_filename") or "")).stem.casefold()
                == str(file_hint).casefold()
            ]
            candidates = by_file if by_file else []
        selected: dict | None = None
        if len(candidates) == 1:
            selected = candidates[0]
        elif candidates and sheet:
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
                matching = [
                    ts for ts in with_sheet if cell_ref in (ts.get("cell_index") or {})
                ]
                selected = matching[0] if matching else with_sheet[0]
            elif with_sheet:
                selected = with_sheet[0]
            else:
                selected = candidates[0]
        elif candidates:
            selected = candidates[0]

        notices: list[dict] = list(entry.get("table_notices") or [])
        for ts in tab_sources:
            for n in ts.get("table_notices") or []:
                if n not in notices:
                    notices.append(n)
        matched_notice = None
        for n in notices:
            if req_id and n.get("attachment_id") == req_id:
                matched_notice = n
                break
            if req_sha and str(n.get("attachment_sha256") or "").casefold() == req_sha:
                matched_notice = n
                break
            fname = str(n.get("filename") or "")
            if (
                file_hint
                and fname
                and (
                    fname.casefold() == str(file_hint).casefold()
                    or Path(fname).stem.casefold() == str(file_hint).casefold()
                )
            ):
                matched_notice = n
                break
            if sheet and sheet in (n.get("available_sheets") or []):
                matched_notice = n
                break
        return selected, matched_notice

    def citation_document(
        self,
        result_path,
        source_id,
        *,
        citation: dict | None = None,
        verify_tabular: bool = False,
    ):
        result = read_json(self.app.path(result_path))
        verify_result(result)
        entry = next(d for d in result["package"]["documents"] if d["id"] == source_id)
        tab_sources = _document_tabular_sources(entry)
        is_tab = bool(
            isinstance(citation, dict)
            and (
                citation.get("source_kind") == "tabular_cell"
                or citation.get("locator_kind") == "tabular_cell"
                or any(
                    citation.get(k) is not None
                    for k in (
                        "attachment_id",
                        "attachment_sha256",
                        "attachment_filename",
                        "sheet",
                        "cell",
                        "cell_ref",
                    )
                )
                or _parse_tabular_citation(citation, entry, tab_sources) is not None
            )
        )
        if is_tab and isinstance(citation, dict):
            selected_ts, matched_notice = self._select_tabular_source_for_citation(
                entry, citation, tab_sources
            )
            parent_source = entry.get("source") or {}
            parent_pdf_sha = str(parent_source.get("pdf_sha256") or "")
            if selected_ts is None:
                return {
                    "locator_kind": "tabular_cell",
                    "source_id": source_id,
                    "parent_paper_id": entry.get("_paper_id") or source_id,
                    "parent_title": parent_source.get("title"),
                    "parent_doi": parent_source.get("doi"),
                    "attachment_id": citation.get("attachment_id")
                    or (
                        matched_notice.get("attachment_id") if matched_notice else None
                    ),
                    "attachment_filename": citation.get("attachment_filename")
                    or (matched_notice.get("filename") if matched_notice else None),
                    "attachment_sha256": citation.get("attachment_sha256")
                    or (
                        matched_notice.get("attachment_sha256")
                        if matched_notice
                        else None
                    ),
                    "receipt_sha256": citation.get("receipt_sha256"),
                    "resolved_path": None,
                    "resolved_receipt_path": None,
                    "resolved_via_rename": False,
                    "verification_status": "oversized" if matched_notice else "missing",
                    "ok": False,
                    "view": None,
                    "sheets": [],
                    "unselected_sheets": [],
                    "table_notices": [matched_notice]
                    if matched_notice
                    else list(entry.get("table_notices") or []),
                    "warnings": [],
                    "citation": deepcopy(citation),
                    "scientific_support": "not-verified",
                }
            ok, status, resolved_att, resolved_rec, via_rename = (
                self._resolve_tabular_attachment_on_disk(selected_ts, parent_pdf_sha)
            )
            view = None
            oversized_notice = matched_notice
            if ok and resolved_att is not None:
                try:
                    view = (
                        read_native_xlsx(resolved_att)
                        if resolved_att.suffix.lower() == ".xlsx"
                        else read_native_delimited(resolved_att)
                    )
                    expected_sha = str(
                        selected_ts.get("attachment_sha256") or ""
                    ).casefold()
                    if (
                        expected_sha
                        and view.get("source_workbook_sha256") != expected_sha
                    ):
                        ok = False
                        status = "sha256_mismatch"
                        view = None
                except NativeTableLimitError as exc:
                    oversized_notice = oversized_notice or make_table_notice(
                        paper_id=selected_ts.get("paper_id"),
                        source_id=source_id,
                        attachment_id=selected_ts.get("attachment_id"),
                        filename=selected_ts.get("attachment_filename")
                        or resolved_att.name,
                        attachment_sha256=selected_ts.get("attachment_sha256"),
                        reason=exc.reason or "max_cells_exceeded",
                        available_sheets=exc.available_sheets,
                        detail=str(exc),
                    )
                    status = "oversized"
            notices = list(selected_ts.get("table_notices") or [])
            if oversized_notice and oversized_notice not in notices:
                notices.append(oversized_notice)
            stored_cell_index = dict(selected_ts.get("cell_index") or {})
            live_cell_index = (
                build_tabular_cell_index(view) if isinstance(view, dict) else None
            )
            effective_cell_index = (
                live_cell_index if live_cell_index is not None else stored_cell_index
            )
            disk_file_ok = bool(ok)
            disk_literal_value = None
            cited_literal_value = citation.get("literal_value")
            effective_reading = citation.get("reading")
            if ok and live_cell_index is not None:
                live_ts = {
                    **selected_ts,
                    "cell_index": live_cell_index,
                    "sheets": summarize_tabular_sheets(view),
                }
                parsed_cit = _parse_tabular_citation(citation, entry, [live_ts]) or {}
                t_sheet = citation.get("sheet") or parsed_cit.get("sheet")
                t_cell = citation.get("cell") or parsed_cit.get("cell")
                t_ref = citation.get("cell_ref") or (
                    f"{t_sheet}!{str(t_cell).upper()}" if t_sheet and t_cell else None
                )
                live_cell = live_cell_index.get(t_ref) if t_ref else None
                if live_cell is not None:
                    disk_literal_value = live_cell.get("literal_value")
                if parsed_cit.get("has_rhs"):
                    cited_literal_value = parsed_cit.get("quoted_literal")
                quote_mismatch = bool(
                    parsed_cit.get("has_rhs")
                    and live_cell is not None
                    and not _tabular_literal_matches(
                        parsed_cit.get("quoted_literal"),
                        live_cell.get("literal_value"),
                    )
                )
                cit_lit_mismatch = bool(
                    citation.get("literal_value") is not None
                    and live_cell is not None
                    and not _tabular_literal_matches(
                        str(citation["literal_value"]),
                        live_cell.get("literal_value"),
                    )
                )
                formula_mismatch = False
                if live_cell is not None and live_cell.get("formula") is not None:
                    live_formula = str(live_cell["formula"]).lstrip("=")
                    if parsed_cit.get("quoted_formula") is not None:
                        formula_mismatch |= (
                            str(parsed_cit["quoted_formula"]).lstrip("=")
                            != live_formula
                        )
                    if citation.get("formula") is not None:
                        formula_mismatch |= (
                            str(citation["formula"]).lstrip("=") != live_formula
                        )
                stored_index_mismatch = bool(
                    stored_cell_index
                    and (
                        (
                            t_ref
                            and t_ref in stored_cell_index
                            and tabular_cells_discrepancies(
                                {t_ref: stored_cell_index[t_ref]}, live_cell_index
                            )
                        )
                        or tabular_cells_discrepancies(
                            stored_cell_index, live_cell_index
                        )
                    )
                )
                if (
                    quote_mismatch
                    or cit_lit_mismatch
                    or formula_mismatch
                    or stored_index_mismatch
                ):
                    status = "value_mismatch"
                    ok = False
                    effective_reading = "tabular-cell-mismatch"
            return {
                "locator_kind": "tabular_cell",
                "source_id": source_id,
                "parent_paper_id": selected_ts.get("paper_id") or source_id,
                "parent_title": parent_source.get("title"),
                "parent_doi": parent_source.get("doi"),
                "attachment_id": selected_ts.get("attachment_id"),
                "attachment_filename": selected_ts.get("attachment_filename"),
                "attachment_sha256": selected_ts.get("attachment_sha256"),
                "receipt_sha256": selected_ts.get("receipt_sha256"),
                "resolved_path": str(resolved_att) if resolved_att else None,
                "resolved_receipt_path": str(resolved_rec) if resolved_rec else None,
                "resolved_via_rename": via_rename,
                "verification_status": status,
                "ok": ok,
                "disk_ok": disk_file_ok,
                "view": view,
                "cell_index": effective_cell_index,
                "stored_cell_index": stored_cell_index,
                "disk_literal_value": disk_literal_value,
                "cited_literal_value": cited_literal_value,
                "effective_reading": effective_reading,
                "sheets": list(
                    summarize_tabular_sheets(view)
                    if view
                    else (selected_ts.get("sheets") or [])
                ),
                "unselected_sheets": list(
                    (view or {}).get("unselected_sheets")
                    or selected_ts.get("unselected_sheets")
                    or []
                ),
                "table_notices": notices,
                "warnings": list(
                    (view or {}).get("warnings") or selected_ts.get("warnings") or []
                ),
                "citation": deepcopy(citation),
                "scientific_support": "not-verified",
            }

        config = {
            "id": source_id,
            **{k: v for k, v in entry["locators"].items() if v is not None},
        }
        source = self.app.check_document(
            config, "parsed" if config.get("artifact") else "direct"
        )
        if source.identity != entry["source"]:
            raise ProcessingError("historical_source_identity_mismatch")
        if verify_tabular and tab_sources:
            parent_pdf_sha = str((entry.get("source") or {}).get("pdf_sha256") or "")
            for ts in tab_sources:
                ok, status, _, _, _ = self._resolve_tabular_attachment_on_disk(
                    ts, parent_pdf_sha
                )
                if not ok:
                    raise ProcessingError(
                        "tabular_source_verification_failed",
                        {
                            "source_id": source_id,
                            "attachment_id": ts.get("attachment_id"),
                            "status": status,
                        },
                    )
        return config

    def pdf_document(self, paper_id, attachment_id=None):
        material = next(
            m
            for m in self._materials([paper_id], bool(attachment_id))
            if attachment_id is None or m["id"] == attachment_id
        )
        return self._snapshot(material)

    def revise(
        self,
        result_path,
        target: dict,
        replacement: dict,
        *,
        reason,
        author,
        confirm=False,
        human=False,
        authority="human",
    ):
        if authority not in {"human", "assistant"}:
            raise ValueError("修订来源必须为人工或 AI 辅助。")
        if authority == "assistant":
            if confirm is not False:
                raise ValueError("人工科学确认不能用于 AI 辅助修订。")
            return self.app.revise_research_result(
                str(result_path),
                {**target, "replacement": replacement, "reason": reason},
                client_identity=author,
            )
        if human is not True:
            raise ProcessingError("explicit_human_revision_required")
        parent_path = self.app.path(result_path)
        parent = read_json(parent_path)
        resolved_tabular_paths: dict[tuple[str, str], dict] = {}
        for d in parent["package"]["documents"]:
            self.citation_document(result_path, d["id"], verify_tabular=True)
            parent_pdf_sha = str((d.get("source") or {}).get("pdf_sha256") or "")
            for ts in _document_tabular_sources(d):
                ok_t, _, res_att, res_rec, _ = self._resolve_tabular_attachment_on_disk(
                    ts, parent_pdf_sha
                )
                if ok_t and res_att is not None:
                    override = {
                        "path": str(res_att),
                        "receipt_path": str(res_rec) if res_rec else None,
                    }
                    if ts.get("attachment_id"):
                        resolved_tabular_paths[(d["id"], str(ts["attachment_id"]))] = (
                            override
                        )
                    if ts.get("attachment_sha256"):
                        resolved_tabular_paths[
                            (d["id"], str(ts["attachment_sha256"]).casefold())
                        ] = override
        child = revise_result(
            parent,
            {
                **target,
                "replacement": replacement,
                "reason": reason,
                "author": author,
                "at": datetime.now(timezone.utc).isoformat(),
                "authority": "human",
                "confirm": confirm,
            },
            resolved_tabular_paths=resolved_tabular_paths or None,
        )
        directory = self.workspace / "revisions" / uuid4().hex
        path = directory / "result.json"
        write_json(path, child)
        outputs = export_results([child], child["task"], directory)
        return {
            "result": str(path),
            "parent_result_id": parent["artifact_id"],
            "authority": "human",
            "confirmed": confirm,
            "outputs": [str(path), *(str(directory / name) for name in outputs)],
        }

    def export(self, paths, *, name="research", formats=None):
        import zipfile

        from aletheia_nexus.processing.contracts import digest

        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise ValueError("Export display name must contain 1–200 characters")
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-_")
        if slug != name or len(slug) > 64:
            slug = (slug[:40] or "export") + "-" + digest(name)[:12]
        # Existing callers keep text-only exports unless HTML is explicitly selected.
        requested_formats = list(formats or [])
        text_formats = [f for f in requested_formats if f != "html"]
        report = self.app.export_research_results(
            paths,
            slug,
            (text_formats or ["markdown"]) if "html" in requested_formats else formats,
        )
        directory = Path(report["directory"])
        native_files, exported_results, warnings = [], [], []

        def record_file(path):
            native_files.append(
                {
                    "path": path.relative_to(directory).as_posix(),
                    "sha256": sha256_file(path),
                    "bytes": path.stat().st_size,
                }
            )

        for index, selected in enumerate(paths, 1):
            original = self.app.path(selected)
            value = read_json(original)
            verify_result(value)
            export_resolved_tab: dict[tuple[str, str], dict] = {}
            for doc in value.get("package", {}).get("documents", []):
                p_sha = str((doc.get("source") or {}).get("pdf_sha256") or "")
                for ts in _document_tabular_sources(doc):
                    ok_t, _, res_att, res_rec, _ = (
                        self._resolve_tabular_attachment_on_disk(ts, p_sha)
                    )
                    if ok_t and res_att is not None:
                        ov = {
                            "path": str(res_att),
                            "receipt_path": str(res_rec) if res_rec else None,
                        }
                        if ts.get("attachment_id"):
                            export_resolved_tab[
                                (doc["id"], str(ts["attachment_id"]))
                            ] = ov
                        if ts.get("attachment_sha256"):
                            export_resolved_tab[
                                (doc["id"], str(ts["attachment_sha256"]).casefold())
                            ] = ov
            tab_disk_report = verify_tabular_sources_on_disk(
                value, resolved_tabular_paths=export_resolved_tab or None
            )
            has_tab_mismatch = any(
                c.get("source_kind") == "tabular_cell"
                and c.get("reading")
                in {"tabular-cell-mismatch", "tabular-value-mismatch"}
                for c in (value.get("validation") or {}).get("citations", [])
            )
            if has_tab_mismatch or not tab_disk_report["ok"]:
                warnings.append(
                    f"结果 {value['artifact_id']} 存在表格 SI 定位冲突或待核对条目，导出保留原答并标记待人工复核。"
                )
            target = directory / "native" / f"result-{index:03d}"
            native = self.app._copy_source_file(original, target / "result.json")
            record_file(native)
            for key in ("task", "package", "history"):
                part = target / (key + ".json")
                write_json(part, value[key])
                record_file(part)
            images = []
            for image in value.get("package", {}).get("images", []):
                fingerprint = image.get("sha256", "")
                if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                    raise ValueError("原生结果的原页图像指纹无效")
                candidates = [original.parent / (fingerprint + ".png")]
                candidates.extend(
                    (self.workspace / "research" / "runs").glob(
                        "*/" + fingerprint + ".png"
                    )
                )
                image_source = next(
                    (
                        p
                        for p in candidates
                        if p.is_file() and sha256_file(self.app.path(p)) == fingerprint
                    ),
                    None,
                )
                if image_source is None:
                    warnings.append(
                        f"原生结果保留图像指纹，但原页图像文件缺失：{fingerprint}"
                    )
                    continue
                copied = self.app._copy_source_file(
                    image_source, target / "images" / (fingerprint + ".png")
                )
                if not any(
                    f["path"] == copied.relative_to(directory).as_posix()
                    for f in native_files
                ):
                    record_file(copied)
                images.append(copied.relative_to(directory).as_posix())
            exported_results.append(
                {
                    "artifact_id": value["artifact_id"],
                    "original_result": str(original),
                    "result_file": native.relative_to(directory).as_posix(),
                    "source_locators_preserved": True,
                    "image_files": images,
                }
            )
        if "html" in requested_formats:
            from aletheia_nexus.processing.materials import render_page

            from .visual_report import write_visual_report

            results, page_images = [], {}
            for selected in paths:
                result = read_json(self.app.path(selected))
                verify_result(result)
                results.append(result)
                for doc in result["task"]["documents"]:
                    # Prioritize pages explicitly requested for figure/table review.
                    requested_pages = [
                        p
                        for req in result["response"].get("requests", [])
                        if req["source_id"] == doc["id"]
                        for p in req.get("pages", [])
                    ]
                    requested_pages.extend(
                        c["page"]
                        for c in result["validation"].get("citations", [])
                        if c.get("source_id") == doc["id"] and c.get("page")
                    )
                    source_images = {}
                    try:
                        source = self.app.check_document(doc, "direct")
                        source.verify()
                        for page in list(dict.fromkeys(requested_pages))[:6]:
                            key = (result["artifact_id"], doc["id"], page)
                            if key not in page_images:
                                source_images[key] = render_page(
                                    source.pdf, page, scale=1600
                                )
                        source.verify()
                        page_images.update(source_images)
                    except (OSError, ValueError, RuntimeError) as exc:
                        # A historical text report remains available if a source moved.
                        warnings.append(
                            f"可视报告的部分原页未能嵌入（{type(exc).__name__}）；已有文字与引用保留。"
                        )
            visual_path = write_visual_report(
                results, directory / "report.html", page_images=page_images
            )
            report["outputs"].append(visual_path.name)
        manifest = {
            "schema": "aletheia-nexus/native-result-export/v1",
            "status": "PARTIAL" if warnings else "COMPLETED",
            "results": exported_results,
            "files": native_files,
            "warnings": warnings,
            "includes_original_pdfs": False,
            "source_location_policy": "原始来源定位保持不变；本包保留完整结果、材料包、任务、历史和可用图像，原PDF按来源哈希另行备份。",
        }
        manifest_path = directory / "native-manifest.json"
        write_json(manifest_path, manifest)
        bundle = directory / "native-results.zip"
        with zipfile.ZipFile(bundle, "x", compression=zipfile.ZIP_DEFLATED) as archive:
            for entry in native_files:
                selected = directory / entry["path"]
                if sha256_file(selected) != entry["sha256"]:
                    raise ValueError("原生导出文件在打包前发生变化")
                archive.write(selected, arcname=entry["path"])
            archive.write(manifest_path, arcname="native-manifest.json")
        info = {
            "display_name": name,
            "directory_identifier": slug,
            "source_results": list(paths),
        }
        info_path = directory / "export-info.json"
        write_json(info_path, info)
        return {
            **report,
            "display_name": name,
            "native_manifest": str(manifest_path),
            "native_bundle": str(bundle),
            "warnings": warnings,
            "outputs": [
                *(str(Path(report["directory"]) / p) for p in report["outputs"]),
                str(info_path),
                str(manifest_path),
                str(bundle),
            ],
        }

    def _lookup_library_paper(self, paper_id: str) -> dict | None:
        get_fn = getattr(self.library, "get", None)
        if callable(get_fn):
            try:
                row = get_fn(paper_id)
                if isinstance(row, dict):
                    return row
            except (StopIteration, KeyError):
                return None
        scan_fn = getattr(self.library, "scan", None)
        if callable(scan_fn):
            for row in (scan_fn() or {}).get("items") or []:
                if isinstance(row, dict) and row.get("id") == paper_id:
                    return row
        return None

    def _verify_authoritative_paper_on_disk(
        self,
        paper_id: str,
        *,
        expected_pdf_sha256: str | None = None,
        expected_sidecar_sha256: str | None = None,
        expected_article_id: str | None = None,
    ) -> tuple[dict, Any]:
        paper = self._lookup_library_paper(paper_id)
        if paper is None:
            raise ProcessingError("evidence_source_missing_or_stale")
        raw_pdf = paper.get("pdf_path")
        raw_sidecar = paper.get("sidecar_path")
        if not raw_pdf or not raw_sidecar:
            raise ProcessingError("evidence_source_missing_or_stale")
        try:
            pdf_path = self._check_tabular_library_path(raw_pdf)
            sidecar_path = self._check_tabular_library_path(raw_sidecar)
        except FileNotFoundError as exc:
            raise ProcessingError("evidence_source_missing_or_stale") from exc
        try:
            parent_source = self.app.check_document(
                {"id": paper_id, "pdf": str(pdf_path), "sidecar": str(sidecar_path)},
                "direct",
            )
            parent_source.verify()
        except FileNotFoundError as exc:
            raise ProcessingError("evidence_source_missing_or_stale") from exc
        except ProcessingError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            raise ProcessingError("evidence_source_missing_or_stale") from exc
        if parent_source.identity.get("document_role") != "ARTICLE":
            raise ProcessingError("evidence_parent_binding_mismatch")
        live_pdf_sha = sha256_file(pdf_path)
        live_sidecar_sha = sha256_file(sidecar_path)
        if (
            live_pdf_sha != parent_source.identity["pdf_sha256"]
            or live_sidecar_sha != parent_source.identity["acquisition_sidecar_sha256"]
        ):
            raise ProcessingError("source_changed")
        if (
            paper.get("pdf_sha256")
            and str(paper["pdf_sha256"]).casefold() != live_pdf_sha
        ):
            raise ProcessingError("source_changed")
        if re.fullmatch(r"paper_[a-f0-9]{24}", paper_id):
            expected_pid = (
                "paper_"
                + hashlib.sha256(
                    f"{live_pdf_sha}:{live_sidecar_sha}".encode()
                ).hexdigest()[:24]
            )
            if expected_pid != paper_id:
                raise ProcessingError("source_changed")
        if expected_pdf_sha256 and str(expected_pdf_sha256).casefold() != live_pdf_sha:
            raise ProcessingError("evidence_parent_binding_mismatch")
        if (
            expected_sidecar_sha256
            and str(expected_sidecar_sha256).casefold() != live_sidecar_sha
        ):
            raise ProcessingError("source_changed")
        if (
            expected_article_id is not None
            and parent_source.identity.get("article_id") != expected_article_id
        ):
            raise ProcessingError("evidence_parent_binding_mismatch")
        return paper, parent_source

    def _resolve_authoritative_tabular_attachment(
        self,
        paper: dict,
        tab: dict,
        paper_id: str,
        parent_identity: dict,
    ) -> dict:
        raw_att_sha = tab.get("sha256")
        raw_rec_sha = tab.get("receipt_sha256")
        if (
            not isinstance(raw_att_sha, str)
            or not _SHA256_HEX_RE.fullmatch(raw_att_sha)
            or not isinstance(raw_rec_sha, str)
            or not _SHA256_HEX_RE.fullmatch(raw_rec_sha)
        ):
            raise ProcessingError("evidence_source_missing_or_stale")
        expected_att_sha = raw_att_sha.casefold()
        expected_receipt_sha = raw_rec_sha.casefold()
        expected_att_id = tab.get("attachment_id")
        expected_role = tab.get("role")

        candidates: list[dict] = []
        for att in paper.get("attachments") or []:
            if not isinstance(att, dict):
                continue
            raw_path = att.get("path") or att.get("pdf_path")
            if not raw_path:
                continue
            if Path(str(raw_path)).suffix.lower() not in _TABULAR_SI_SUFFIXES:
                continue
            att_role = att.get("role", "SUPPLEMENT")
            if att_role not in _TABULAR_SI_ROLES:
                continue
            if expected_role and att_role != expected_role:
                continue
            if expected_att_id and att.get("id") != expected_att_id:
                continue
            if str(att.get("sha256") or "").casefold() != expected_att_sha:
                continue
            candidates.append(att)

        if len(candidates) > 1:
            filtered: list[dict] = []
            for att in candidates:
                raw_path = att.get("path") or att.get("pdf_path")
                rec_raw = att.get("source") or str(
                    find_json_path(
                        Path(str(raw_path)).with_name(
                            Path(str(raw_path)).name + ".attachment.json"
                        )
                    )
                )
                try:
                    rp = self._check_tabular_library_path(rec_raw)
                    if sha256_file(rp) == expected_receipt_sha:
                        filtered.append(att)
                except (OSError, ValueError, RuntimeError):
                    continue
            candidates = filtered

        if len(candidates) != 1:
            if tab.get("path"):
                try:
                    ap = self._check_tabular_library_path(tab["path"])
                    if sha256_file(ap) != expected_att_sha:
                        raise ProcessingError("source_changed")
                except FileNotFoundError:
                    pass
                except ProcessingError:
                    raise
                except (OSError, ValueError):
                    pass
            if tab.get("receipt_path"):
                try:
                    rp = self._check_tabular_library_path(tab["receipt_path"])
                    rbytes = rp.read_bytes()
                    if hashlib.sha256(rbytes).hexdigest() != expected_receipt_sha:
                        raise ProcessingError("source_changed")
                    rdata = json.loads(rbytes.decode("utf-8-sig"))
                    if isinstance(rdata, dict) and isinstance(
                        rdata.get("parent"), dict
                    ):
                        rec_parent_sha = str(
                            rdata["parent"].get("pdf_sha256") or ""
                        ).casefold()
                        if (
                            rec_parent_sha
                            and rec_parent_sha != parent_identity["pdf_sha256"]
                        ):
                            raise ProcessingError("evidence_parent_binding_mismatch")
                except FileNotFoundError:
                    pass
                except ProcessingError:
                    raise
                except (OSError, ValueError):
                    pass
            if expected_att_id:
                for att in paper.get("attachments") or []:
                    if isinstance(att, dict) and att.get("id") == expected_att_id:
                        raise ProcessingError("source_changed")
                scan_fn = getattr(self.library, "scan", None)
                if callable(scan_fn):
                    for other in (scan_fn() or {}).get("items") or []:
                        if not isinstance(other, dict) or other.get("id") == paper_id:
                            continue
                        for att in other.get("attachments") or []:
                            if (
                                isinstance(att, dict)
                                and att.get("id") == expected_att_id
                            ):
                                raise ProcessingError(
                                    "evidence_parent_binding_mismatch"
                                )
            raise ProcessingError("evidence_source_missing_or_stale")

        auth_att = candidates[0]
        try:
            validated_tab = self._validate_tabular_attachment(
                auth_att, paper_id, parent_identity
            )
        except NativeTableLimitError:
            raise
        except FileNotFoundError as exc:
            raise ProcessingError("evidence_source_missing_or_stale") from exc
        except ProcessingError as exc:
            if exc.code == "attachment hash does not match its registry":
                raise ProcessingError("source_changed") from exc
            raise
        except (OSError, ValueError) as exc:
            raise ProcessingError("evidence_source_missing_or_stale") from exc

        if (
            validated_tab["att_sha256"] != expected_att_sha
            or validated_tab["receipt_sha256"] != expected_receipt_sha
        ):
            raise ProcessingError("source_changed")
        if tab.get("standalone_sha256"):
            if (
                validated_tab.get("standalone_sha256")
                != str(tab["standalone_sha256"]).casefold()
            ):
                raise ProcessingError("source_changed")
        if tab.get("standalone_path") and not validated_tab.get("standalone_path"):
            raise ProcessingError("source_changed")
        return validated_tab

    def _verify_tabular_hit_for_export(
        self, hit: dict, verified_tables: dict
    ) -> tuple[dict, list[tuple[Path, str]]]:
        tab = hit.get("tabular_si")
        if not isinstance(tab, dict):
            raise ProcessingError("evidence_source_missing_or_stale")
        hit_paper_id = hit.get("paper_id")
        tab_paper_id = tab.get("paper_id")
        if (
            not isinstance(hit_paper_id, str)
            or not hit_paper_id
            or not isinstance(tab_paper_id, str)
            or not tab_paper_id
            or hit_paper_id != tab_paper_id
        ):
            raise ProcessingError("evidence_parent_binding_mismatch")
        paper_id = tab_paper_id

        tab_sheet = tab.get("sheet")
        if not isinstance(tab_sheet, str) or not tab_sheet:
            raise ProcessingError("evidence_tabular_coordinate_mismatch")
        if hit.get("sheet") is not None and hit.get("sheet") != tab_sheet:
            raise ProcessingError("evidence_tabular_coordinate_mismatch")

        tab_row = tab.get("row")
        if isinstance(tab_row, bool) or not isinstance(tab_row, int) or tab_row < 1:
            raise ProcessingError("evidence_tabular_coordinate_mismatch")
        if hit.get("row") is not None:
            hit_row = hit.get("row")
            if (
                isinstance(hit_row, bool)
                or not isinstance(hit_row, int)
                or hit_row != tab_row
            ):
                raise ProcessingError("evidence_tabular_coordinate_mismatch")

        unit_id = hit.get("unit_id")
        if unit_id is not None and unit_id != f"{tab_sheet}:row:{tab_row}":
            raise ProcessingError("evidence_tabular_coordinate_mismatch")

        raw_tab_coords = tab.get("coordinates")
        if raw_tab_coords is None and tab.get("coordinate"):
            raw_tab_coords = [tab["coordinate"]]
        if (
            not isinstance(raw_tab_coords, (list, tuple))
            or not raw_tab_coords
            or any(not isinstance(c, str) or not c for c in raw_tab_coords)
        ):
            raise ProcessingError("evidence_tabular_coordinate_mismatch")
        tab_coords = list(dict.fromkeys(raw_tab_coords))

        if hit.get("coordinates") is not None:
            raw_hit_coords = hit.get("coordinates")
            if (
                not isinstance(raw_hit_coords, (list, tuple))
                or any(not isinstance(c, str) or not c for c in raw_hit_coords)
                or set(raw_hit_coords) != set(tab_coords)
            ):
                raise ProcessingError("evidence_tabular_coordinate_mismatch")
        if tab.get("coordinate") is not None and tab["coordinate"] not in tab_coords:
            raise ProcessingError("evidence_tabular_coordinate_mismatch")
        if (
            hit.get("coordinate") is not None
            and tab.get("coordinate") is not None
            and hit["coordinate"] != tab["coordinate"]
        ):
            raise ProcessingError("evidence_tabular_coordinate_mismatch")

        parsed_coords: list[tuple[str, str, int]] = []
        for coord in tab_coords:
            m = _TABULAR_COORD_RE.fullmatch(coord)
            if m is None or m.group(1) != tab_sheet or int(m.group(3)) != tab_row:
                raise ProcessingError("evidence_tabular_coordinate_mismatch")
            parsed_coords.append((m.group(1), m.group(2), int(m.group(3))))

        raw_src = hit.get("source")
        src: dict[str, Any] = raw_src if isinstance(raw_src, dict) else {}
        raw_src_parent = src.get("parent")
        src_parent: dict[str, Any] = (
            raw_src_parent if isinstance(raw_src_parent, dict) else {}
        )
        tab_parent_pdf = tab.get("parent_pdf_sha256")
        src_parent_pdf = src_parent.get("pdf_sha256")
        if (
            tab_parent_pdf
            and src_parent_pdf
            and str(tab_parent_pdf).casefold() != str(src_parent_pdf).casefold()
        ):
            raise ProcessingError("evidence_parent_binding_mismatch")
        expected_parent_pdf = tab_parent_pdf or src_parent_pdf

        tab_parent_sidecar = tab.get("parent_sidecar_sha256")
        src_parent_sidecar = src_parent.get("acquisition_sidecar_sha256")
        if (
            tab_parent_sidecar
            and src_parent_sidecar
            and str(tab_parent_sidecar).casefold() != str(src_parent_sidecar).casefold()
        ):
            raise ProcessingError("evidence_parent_binding_mismatch")
        expected_parent_sidecar = tab_parent_sidecar or src_parent_sidecar

        tab_parent_article = tab.get("parent_article_id")
        src_parent_article = src_parent.get("article_id")
        if (
            tab_parent_article is not None
            and src_parent_article is not None
            and tab_parent_article != src_parent_article
        ):
            raise ProcessingError("evidence_parent_binding_mismatch")
        expected_parent_article = (
            tab_parent_article if tab_parent_article is not None else src_parent_article
        )
        if (
            src.get("pdf_sha256")
            and tab.get("sha256")
            and str(src["pdf_sha256"]).casefold() != str(tab["sha256"]).casefold()
        ):
            raise ProcessingError("source_changed")

        # One export may include thousands of rows from a single workbook.
        # Reuse only an identical, verified binding within this write. Each row
        # still checks its coordinates and contents; all files are rehashed below.
        binding = digest(
            {
                "parent": [
                    paper_id,
                    expected_parent_pdf,
                    expected_parent_sidecar,
                    expected_parent_article,
                ],
                "attachment": {
                    name: tab.get(name)
                    for name in (
                        "attachment_id",
                        "role",
                        "sha256",
                        "receipt_sha256",
                        "standalone_sha256",
                        "standalone_path",
                        "path",
                    )
                },
            }
        )
        if binding not in verified_tables:
            paper, parent_source = self._verify_authoritative_paper_on_disk(
                paper_id,
                expected_pdf_sha256=expected_parent_pdf,
                expected_sidecar_sha256=expected_parent_sidecar,
                expected_article_id=expected_parent_article,
            )
            validated_tab = self._resolve_authoritative_tabular_attachment(
                paper, tab, paper_id, parent_source.identity
            )

            rows_by_sheet = {
                sheet["sheet"]: {row["row"]: row for row in sheet.get("rows", [])}
                for sheet in validated_tab["view"].get("sheets", [])
            }
            verified_tables[binding] = parent_source, validated_tab, rows_by_sheet
        parent_source, validated_tab, rows_by_sheet = verified_tables[binding]

        if "id" in hit and hit["id"] is not None:
            raw_hit_id = hit["id"]
            expected_new_id = _tabular_hit_id(
                paper_id,
                validated_tab["id"],
                validated_tab["att_sha256"],
                validated_tab["receipt_sha256"],
                tab_sheet,
                tab_row,
            )
            expected_legacy_id = (
                "hit:"
                + hashlib.sha256(
                    f"{validated_tab['att_sha256']}:{tab_sheet}:row:{tab_row}".encode()
                ).hexdigest()
            )
            if not isinstance(raw_hit_id, str) or raw_hit_id not in {
                expected_new_id,
                expected_legacy_id,
            }:
                raise ProcessingError("evidence_tabular_coordinate_mismatch")

        actual_att_path: Path = validated_tab["att_path"]
        actual_filename: str = validated_tab["filename"]
        raw_hit_filename = tab.get("filename")
        hit_filename = (
            str(raw_hit_filename) if raw_hit_filename is not None else actual_filename
        )
        is_delimited = actual_att_path.suffix.lower() in {".csv", ".tsv"}
        was_relocated = False
        raw_tab_path = tab.get("path")
        if isinstance(raw_tab_path, str) and raw_tab_path.strip():
            try:
                old_abs = Path(os.path.abspath(raw_tab_path))
                if os.path.normcase(str(old_abs)) != os.path.normcase(
                    str(actual_att_path)
                ):
                    same_live = False
                    if old_abs.exists():
                        try:
                            same_live = os.path.samefile(old_abs, actual_att_path)
                        except OSError:
                            same_live = False
                    was_relocated = not same_live
            except OSError:
                was_relocated = True
        if (
            not was_relocated
            and raw_hit_filename is not None
            and (
                not isinstance(raw_hit_filename, str)
                or raw_hit_filename != actual_filename
            )
        ):
            raise ProcessingError("evidence_tabular_coordinate_mismatch")

        view_sheets = validated_tab["view"].get("sheets", [])
        actual_sheet = None
        if is_delimited:
            if len(view_sheets) == 1:
                only_sheet = view_sheets[0]
                if tab_sheet == only_sheet["sheet"]:
                    actual_sheet = only_sheet
                elif was_relocated and tab_sheet == (
                    Path(hit_filename).stem or "Sheet1"
                ):
                    actual_sheet = only_sheet
        else:
            actual_sheet = next(
                (s for s in view_sheets if s.get("sheet") == tab_sheet), None
            )
        if actual_sheet is None:
            raise ProcessingError("evidence_tabular_coordinate_mismatch")
        actual_sheet_name = str(actual_sheet["sheet"])

        actual_row = rows_by_sheet[actual_sheet_name].get(tab_row)
        if actual_row is None:
            raise ProcessingError("evidence_tabular_coordinate_mismatch")

        current_all_cells, current_display_cells, current_row_text = (
            _extract_tabular_row(actual_row, actual_sheet_name)
        )
        if not current_display_cells:
            raise ProcessingError("evidence_tabular_coordinate_mismatch")
        pre_all_cells, _, pre_row_text = _extract_tabular_row(actual_row, tab_sheet)

        display_cols = {c["column"] for c in current_display_cells}
        for _, col_part, _ in parsed_coords:
            if col_part not in display_cols:
                raise ProcessingError("evidence_tabular_coordinate_mismatch")
        canonical_coords = [
            f"{actual_sheet_name}!{col_part}{tab_row}"
            for _, col_part, _ in parsed_coords
        ]
        canonical_text = f"[{actual_filename}] {current_row_text}"
        expected_texts = {canonical_text}
        if was_relocated:
            expected_texts.add(f"[{hit_filename}] {pre_row_text}")
        if "text" in hit and hit["text"] is not None:
            if not isinstance(hit["text"], str) or hit["text"] not in expected_texts:
                raise ProcessingError("evidence_tabular_content_mismatch")

        if "cells" in hit and hit["cells"] is not None:
            raw_cells = hit["cells"]
            if not isinstance(raw_cells, list) or not raw_cells:
                raise ProcessingError("evidence_tabular_content_mismatch")
            disk_cell_map: dict[str, tuple[dict, str]] = {
                c["coordinate"]: (c, actual_sheet_name) for c in current_all_cells
            }
            if was_relocated:
                for c in pre_all_cells:
                    disk_cell_map.setdefault(c["coordinate"], (c, tab_sheet))
            seen_cell_coords: set[str] = set()
            seen_cell_cols: set[str] = set()
            for hc in raw_cells:
                if not isinstance(hc, dict):
                    raise ProcessingError("evidence_tabular_content_mismatch")
                hc_coord = hc.get("coordinate")
                if not isinstance(hc_coord, str) or hc_coord not in disk_cell_map:
                    raise ProcessingError("evidence_tabular_coordinate_mismatch")
                disk_c, expected_cell_sheet = disk_cell_map[hc_coord]
                if "sheet" in hc and hc["sheet"] != expected_cell_sheet:
                    raise ProcessingError("evidence_tabular_coordinate_mismatch")
                if "cell" in hc and hc["cell"] != disk_c["cell"]:
                    raise ProcessingError("evidence_tabular_coordinate_mismatch")
                if "column" in hc and hc["column"] != disk_c["column"]:
                    raise ProcessingError("evidence_tabular_coordinate_mismatch")
                disk_lit = "" if disk_c["literal"] is None else disk_c["literal"]
                if "literal" in hc and hc["literal"] not in {
                    disk_c["literal"],
                    disk_lit,
                }:
                    raise ProcessingError("evidence_tabular_content_mismatch")
                if "formula" in hc and hc["formula"] != disk_c["formula"]:
                    raise ProcessingError("evidence_tabular_content_mismatch")
                if (
                    "cached_value" in hc
                    and hc["cached_value"] != disk_c["cached_value"]
                ):
                    raise ProcessingError("evidence_tabular_content_mismatch")
                if "cache_state" in hc and hc["cache_state"] != disk_c["cache_state"]:
                    raise ProcessingError("evidence_tabular_content_mismatch")
                if "is_blank" in hc and (
                    not isinstance(hc["is_blank"], bool)
                    or hc["is_blank"] != disk_c["is_blank"]
                ):
                    raise ProcessingError("evidence_tabular_content_mismatch")
                seen_cell_coords.add(hc_coord)
                seen_cell_cols.add(str(disk_c["column"]))
            tab_cols = {col_part for _, col_part, _ in parsed_coords}
            if seen_cell_cols != tab_cols or (
                seen_cell_coords != set(tab_coords)
                and not (was_relocated and seen_cell_coords == set(canonical_coords))
            ):
                raise ProcessingError("evidence_tabular_coordinate_mismatch")

        canonical_entry_id = _tabular_hit_id(
            paper_id,
            validated_tab["id"],
            validated_tab["att_sha256"],
            validated_tab["receipt_sha256"],
            actual_sheet_name,
            tab_row,
        )
        entry: dict = {
            "id": canonical_entry_id,
            "attachment_id": validated_tab["id"],
            "paper_id": paper_id,
            "role": validated_tab["role"],
            "filename": actual_filename,
            "sha256": validated_tab["att_sha256"],
            "receipt_sha256": validated_tab["receipt_sha256"],
            "parent_pdf_sha256": parent_source.identity["pdf_sha256"],
            "parent_sidecar_sha256": parent_source.identity[
                "acquisition_sidecar_sha256"
            ],
            **(
                {"standalone_sha256": validated_tab["standalone_sha256"]}
                if validated_tab.get("standalone_sha256")
                else {}
            ),
            "sheet": actual_sheet_name,
            "row": tab_row,
            "coordinates": canonical_coords,
            "cells": current_all_cells,
            "text": canonical_text,
        }
        toctou_pairs: list[tuple[Path, str]] = [
            (parent_source.pdf, parent_source.identity["pdf_sha256"]),
            (
                parent_source.sidecar,
                parent_source.identity["acquisition_sidecar_sha256"],
            ),
            (actual_att_path, validated_tab["att_sha256"]),
            (validated_tab["receipt_path"], validated_tab["receipt_sha256"]),
        ]
        if validated_tab.get("standalone_path") and validated_tab.get(
            "standalone_sha256"
        ):
            toctou_pairs.append(
                (validated_tab["standalone_path"], validated_tab["standalone_sha256"])
            )
        return entry, toctou_pairs

    def _verify_pdf_hit_for_export(
        self, hit: dict
    ) -> tuple[Any, dict, list[int], str | None, list[tuple[Path, str]]]:
        if hit.get("kind") == "tabular_row":
            raise ProcessingError("evidence_source_missing_or_stale")
        raw_doc_config = hit.get("document")
        if isinstance(raw_doc_config, dict):
            doc_config = {
                k: raw_doc_config[k]
                for k in (
                    "id",
                    "pdf",
                    "sidecar",
                    "artifact",
                    "pages",
                    "image_pages",
                    "corrections",
                )
                if k in raw_doc_config
            }
            doc_config.setdefault("id", "selected")
            if not doc_config.get("pdf") and hit.get("pdf"):
                doc_config["pdf"] = hit.get("pdf")
            if not doc_config.get("artifact") and hit.get("artifact"):
                doc_config["artifact"] = hit.get("artifact")
        else:
            doc_config = {
                "id": "selected",
                "pdf": hit.get("pdf"),
                "artifact": hit.get("artifact"),
            }
        if (
            not isinstance(doc_config.get("pdf"), str)
            or not doc_config["pdf"].strip()
            or not isinstance(doc_config.get("artifact"), str)
            or not doc_config["artifact"].strip()
        ):
            raise ProcessingError("evidence_source_missing_or_stale")
        try:
            source = self.app.check_document(doc_config, "parsed")
            source.verify()
        except FileNotFoundError as exc:
            raise ProcessingError("evidence_source_missing_or_stale") from exc
        except ProcessingError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            raise ProcessingError("evidence_source_missing_or_stale") from exc

        artifact_doc = source.artifact.document
        artifact_id = artifact_doc["artifact_id"]
        if (
            hit.get("parsed_artifact_id") is not None
            and hit.get("parsed_artifact_id") != artifact_id
        ):
            raise ProcessingError("evidence_source_missing_or_stale")

        if hit.get("unit_id") is not None:
            unit_map = {u["id"]: u for u in content_units(artifact_doc)}
            unit = unit_map.get(hit["unit_id"])
            if unit is None:
                raise ProcessingError("evidence_source_missing_or_stale")
            expected_hit_id = (
                "hit:"
                + hashlib.sha256(
                    (artifact_id + ":" + str(hit["unit_id"])).encode()
                ).hexdigest()
            )
            if hit.get("id") is not None and hit["id"] != expected_hit_id:
                raise ProcessingError("evidence_pdf_content_mismatch")
            blocks = {b["id"]: b for b in artifact_doc["blocks"]}
            canonical_pages = sorted({blocks[bid]["page"] for bid in unit["block_ids"]})
            if hit.get("pages") is not None:
                raw_pages = hit["pages"]
                if (
                    not isinstance(raw_pages, list)
                    or any(
                        isinstance(p, bool) or not isinstance(p, int) for p in raw_pages
                    )
                    or sorted(set(raw_pages)) != canonical_pages
                ):
                    raise ProcessingError("evidence_pdf_content_mismatch")
            if hit.get("text") is not None and hit["text"] != unit["text"]:
                raise ProcessingError("evidence_pdf_content_mismatch")
            canonical_hit_id: str | None = expected_hit_id
        else:
            if any(
                hit.get(field) is not None
                for field in ("text", "id", "kind", "block_ids")
            ):
                raise ProcessingError("evidence_pdf_content_mismatch")
            raw_pages = hit.get("pages")
            page_count = artifact_doc["source"]["page_count"]
            if (
                not isinstance(raw_pages, list)
                or not raw_pages
                or any(
                    isinstance(p, bool)
                    or not isinstance(p, int)
                    or not 1 <= p <= page_count
                    for p in raw_pages
                )
            ):
                raise ProcessingError("evidence_pdf_content_mismatch")
            canonical_pages = sorted(set(raw_pages))
            canonical_hit_id = None

        toctou_pairs: list[tuple[Path, str]] = [
            (source.pdf, source.identity["pdf_sha256"]),
            (source.sidecar, source.identity["acquisition_sidecar_sha256"]),
        ]
        paper_id = hit.get("paper_id")
        role = source.identity.get("document_role", "ARTICLE")
        if role == "ARTICLE":
            if isinstance(paper_id, str) and paper_id:
                _, auth_parent = self._verify_authoritative_paper_on_disk(
                    paper_id,
                    expected_pdf_sha256=source.identity["pdf_sha256"],
                    expected_sidecar_sha256=source.identity[
                        "acquisition_sidecar_sha256"
                    ],
                    expected_article_id=source.identity.get("article_id"),
                )
            else:
                auth_parent = None
                scan_fn = getattr(self.library, "scan", None)
                if callable(scan_fn):
                    for row in (scan_fn() or {}).get("items") or []:
                        if not isinstance(row, dict) or not row.get("id"):
                            continue
                        try:
                            _, cand_parent = self._verify_authoritative_paper_on_disk(
                                str(row["id"]),
                                expected_pdf_sha256=source.identity["pdf_sha256"],
                                expected_sidecar_sha256=source.identity[
                                    "acquisition_sidecar_sha256"
                                ],
                                expected_article_id=source.identity.get("article_id"),
                            )
                            auth_parent = cand_parent
                            break
                        except ProcessingError:
                            continue
                if auth_parent is None:
                    raise ProcessingError("evidence_source_missing_or_stale")
            toctou_pairs.extend(
                [
                    (auth_parent.pdf, auth_parent.identity["pdf_sha256"]),
                    (
                        auth_parent.sidecar,
                        auth_parent.identity["acquisition_sidecar_sha256"],
                    ),
                ]
            )
        elif role == "SUPPLEMENT":
            parent_info = source.identity.get("parent") or {}
            expected_parent_pdf = parent_info.get("pdf_sha256")
            expected_parent_article = parent_info.get("article_id")
            if isinstance(paper_id, str) and paper_id:
                paper, auth_parent = self._verify_authoritative_paper_on_disk(
                    paper_id,
                    expected_pdf_sha256=expected_parent_pdf,
                    expected_article_id=expected_parent_article,
                )
            else:
                found_paper: dict[str, Any] | None = None
                found_parent: Any = None
                scan_fn = getattr(self.library, "scan", None)
                if callable(scan_fn):
                    for row in (scan_fn() or {}).get("items") or []:
                        if not isinstance(row, dict) or not row.get("id"):
                            continue
                        try:
                            cand_paper, cand_parent = (
                                self._verify_authoritative_paper_on_disk(
                                    str(row["id"]),
                                    expected_pdf_sha256=expected_parent_pdf,
                                    expected_article_id=expected_parent_article,
                                )
                            )
                            found_paper, found_parent = cand_paper, cand_parent
                            break
                        except ProcessingError:
                            continue
                if found_paper is None or found_parent is None:
                    raise ProcessingError("evidence_source_missing_or_stale")
                paper, auth_parent = found_paper, found_parent
            verified_si = None
            for att in paper.get("attachments") or []:
                if not isinstance(att, dict):
                    continue
                raw_att_path = att.get("path") or att.get("pdf_path")
                if not raw_att_path or Path(str(raw_att_path)).suffix.lower() != ".pdf":
                    continue
                if att.get("role", "SUPPLEMENT") not in {"SUPPLEMENT", "SI"}:
                    continue
                if (
                    att.get("sha256")
                    and str(att["sha256"]).casefold() != source.identity["pdf_sha256"]
                ):
                    continue
                raw_att_sidecar = att.get("sidecar_path") or str(
                    acquisition_sidecar_path(raw_att_path)
                )
                try:
                    att_pdf = self._check_tabular_library_path(raw_att_path)
                    att_sidecar = self._check_tabular_library_path(raw_att_sidecar)
                    si_source = self.app.check_document(
                        {
                            "id": att.get("id") or "si",
                            "pdf": str(att_pdf),
                            "sidecar": str(att_sidecar),
                        },
                        "direct",
                    )
                    si_source.verify()
                    if (
                        si_source.identity["pdf_sha256"]
                        == source.identity["pdf_sha256"]
                        and si_source.identity["acquisition_sidecar_sha256"]
                        == source.identity["acquisition_sidecar_sha256"]
                    ):
                        verified_si = si_source
                        break
                except (OSError, ValueError, RuntimeError):
                    continue
            if verified_si is None:
                raise ProcessingError("evidence_source_missing_or_stale")
            toctou_pairs.extend(
                [
                    (auth_parent.pdf, auth_parent.identity["pdf_sha256"]),
                    (
                        auth_parent.sidecar,
                        auth_parent.identity["acquisition_sidecar_sha256"],
                    ),
                    (verified_si.pdf, verified_si.identity["pdf_sha256"]),
                    (
                        verified_si.sidecar,
                        verified_si.identity["acquisition_sidecar_sha256"],
                    ),
                ]
            )
        else:
            raise ProcessingError("evidence_parent_binding_mismatch")

        return source, doc_config, canonical_pages, canonical_hit_id, toctou_pairs

    def export_evidence(self, hits, *, context_pages=1, search_report=None) -> dict:
        if not hits:
            raise ValueError("Select evidence first")
        entries: dict[str, CorpusDocument] = {}
        selections: dict[str, set[int]] = {}
        verified_tables: dict = {}
        verified_pdf_sources: dict[str, tuple[Any, dict]] = {}
        tabular_entries: list[dict] = []
        selected_ids: list[str] = []
        toctou_pairs: list[tuple[Path, str]] = []

        for hit in hits:
            if not isinstance(hit, dict):
                raise ProcessingError("evidence_source_missing_or_stale")
            if hit.get("tabular_si") or hit.get("kind") == "tabular_row":
                tab_entry, pairs = self._verify_tabular_hit_for_export(
                    hit, verified_tables
                )
                tabular_entries.append(tab_entry)
                selected_ids.append(str(tab_entry["id"]))
                toctou_pairs.extend(pairs)
            else:
                source, doc_config, canonical_pages, canonical_hit_id, pairs = (
                    self._verify_pdf_hit_for_export(hit)
                )
                key = source.artifact.document["artifact_id"]
                entries[key] = CorpusDocument(
                    source.artifact.path,
                    source.pdf,
                    source.artifact,
                    source.artifact.document,
                )
                verified_pdf_sources[key] = (source, doc_config)
                selections.setdefault(key, set()).update(canonical_pages)
                if canonical_hit_id:
                    selected_ids.append(canonical_hit_id)
                toctou_pairs.extend(pairs)

        if not entries and not tabular_entries:
            raise ValueError("Select evidence first")

        pack: dict[str, Any]
        if entries:
            corpus_root = Path(
                os.path.commonpath(
                    [
                        str(p.parent)
                        for entry in entries.values()
                        for p in (entry.path, entry.pdf)
                    ]
                )
            )
            pack = build_evidence_pack(
                Corpus(corpus_root, list(entries.values()), [], []),
                document_pages={k: sorted(v) for k, v in selections.items()},
                context_pages=context_pages,
                tabular_evidence=tabular_entries or None,
                selected_hit_ids=selected_ids,
                scope="selected_search_results",
            )
            for source_obj, doc_config in verified_pdf_sources.values():
                self.app.check_document(doc_config, "parsed").verify()
                source_obj.verify()
        else:
            pack = build_evidence_pack(
                None,
                context_pages=context_pages,
                tabular_evidence=tabular_entries,
                selected_hit_ids=selected_ids,
                scope="selected_search_results",
            )

        if search_report is not None:
            # The PDF subset used to build this pack does not describe what
            # was searched. Keep both coverages inside the canonical digest.
            ordered_ids = [h["id"] for h in search_report["hits"]]
            if ordered_ids != selected_ids or len(set(ordered_ids)) != len(ordered_ids):
                raise ProcessingError("evidence_source_missing_or_stale")
            coverage = deepcopy(search_report["coverage"])
            notices = search_report.get("table_notices", [])
            if notices:
                coverage["complete"] = False
            pack = finalize_evidence_pack(
                {
                    **pack,
                    "query": search_report["query"],
                    "coverage": coverage,
                    "selection_coverage": pack["coverage"],
                    "search_context": {
                        "scope": search_report["scope"],
                        "snapshot_id": search_report["snapshot_id"],
                        "search_scope": search_report["search_scope"],
                        "total_hits": search_report["total_hits"],
                        "total_paper_count": search_report["total_paper_count"],
                        "tabular_hit_count": search_report["tabular_hit_count"],
                        "export_mode": search_report["export_mode"],
                        "offset": search_report["offset"],
                        "limit": search_report["limit"],
                        "exported_hits": len(ordered_ids),
                        "exported_paper_count": search_report["paper_count"],
                        "ordered_hit_ids": ordered_ids,
                        "table_notices": notices,
                    },
                }
            )

        # Final atomic pre-write verification of every live file in the batch.
        seen_paths: dict[Path, str] = {}
        for path, expected_sha in toctou_pairs:
            prev = seen_paths.get(path)
            if prev is not None and prev != expected_sha:
                raise ProcessingError("source_changed")
            seen_paths[path] = expected_sha
        for path, expected_sha in seen_paths.items():
            try:
                if sha256_file(path) != expected_sha:
                    raise ProcessingError("source_changed")
            except FileNotFoundError as exc:
                raise ProcessingError("evidence_source_missing_or_stale") from exc

        md_text = evidence_markdown(pack)
        directory = self.workspace / "exports" / ("evidence-" + uuid4().hex[:12])
        try:
            write_json(directory / "evidence.json", pack)
            write_ai_export(directory / "evidence.md", md_text)
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        return {
            "directory": str(directory),
            "artifact_id": pack["artifact_id"],
            "size": dict(pack["size"]),
            "included_count": len(pack.get("included") or []),
            "tabular_count": len(pack.get("tabular_evidence") or []),
            "selected_hit_ids": list(pack.get("selected_hit_ids") or []),
            "outputs": [
                str(directory / "evidence.json"),
                str(directory / "evidence.md"),
            ],
        }

    def close(self):
        self._search_cache_closed = True
        self._search_session = None
        self.app.close()
