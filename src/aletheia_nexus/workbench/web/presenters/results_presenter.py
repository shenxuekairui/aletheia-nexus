"""Pure Python presenter for /results split verification, aliases, citations, and export."""

from __future__ import annotations

import re
from typing import Any

from aletheia_nexus.workbench.revisions import revision_history_rows
from aletheia_nexus.workbench.scientific_text import scientific_filename_text

_TABULAR_REF_RE = re.compile(
    r"(?:^|[\s(:：])(?:[^\s!|]+!)?(?P<ref>[^!\n|=]+?![A-Z]+[1-9][0-9]*)(?:\s*=|$|\s|\|)"
)


def is_tabular_citation(citation: dict[str, Any] | None) -> bool:
    if not isinstance(citation, dict):
        return False
    if citation.get("source_kind") == "tabular_cell" or (
        citation.get("locator_kind") == "tabular_cell"
    ):
        return True
    if any(
        citation.get(k) is not None
        for k in (
            "attachment_id",
            "attachment_sha256",
            "attachment_filename",
            "sheet",
            "cell",
            "cell_ref",
        )
    ):
        return True
    if citation.get("block_id") is None and isinstance(citation.get("quote"), str):
        return _TABULAR_REF_RE.search(citation["quote"]) is not None
    return False


def tabular_coord_label(citation: dict[str, Any]) -> str:
    if citation.get("cell_ref"):
        return str(citation["cell_ref"])
    if citation.get("sheet") and citation.get("cell"):
        return f"{citation['sheet']}!{citation['cell']}"
    quote = str(citation.get("quote") or "")
    matched = _TABULAR_REF_RE.search(quote)
    if matched is not None:
        return matched.group("ref").strip()
    return str(
        citation.get("sheet")
        or citation.get("cell")
        or citation.get("attachment_filename")
        or "SI"
    )


def resolve_validated_citation(
    citation: dict[str, Any], raw_result: dict[str, Any] | None
) -> dict[str, Any]:
    """Attach validation provenance (reading, attachment_sha256, sheet/cell, literal) onto a citation."""
    if not isinstance(raw_result, dict):
        return dict(citation)
    validated_list = (raw_result.get("validation") or {}).get("citations") or []
    matched = None
    for item in validated_list:
        if not isinstance(item, dict):
            continue
        if all(item.get(k) == v for k, v in citation.items()):
            matched = item
            break
    if matched is None:
        return dict(citation)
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
        if key in matched:
            enriched[key] = matched[key]
    return enriched


def format_citation_button_label(
    citation: dict[str, Any], aliases: dict[str, dict[str, Any]]
) -> str:
    sid = str(citation.get("source_id") or "")
    alias = (aliases.get(sid) or {}).get("alias") or sid[:8]
    if is_tabular_citation(citation):
        return f"{alias} SI · {tabular_coord_label(citation)}"
    pg = int(citation.get("page") or 1)
    return f"{alias} P.{pg}"


def result_version_label(summary: dict[str, Any]) -> str:
    prefix = (
        f"[跨论文比较 · {summary.get('paper_count', 0)} 篇]"
        if summary.get("comparison")
        else "[单文/组任务]"
    )
    goal = scientific_filename_text(
        str(
            summary.get("goal")
            or summary.get("objective")
            or summary.get("label")
            or summary.get("id")
            or "未命名成果"
        )
    )
    rev = int(summary.get("revisions") or 0)
    return f"{prefix} {goal}（v{rev + 1}）"


def build_source_aliases(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map immutable source_id -> human-readable 文献N / 文献N的SIk aliases."""
    sources = (
        result.get("sources") or (result.get("package") or {}).get("documents") or []
    )
    article_index_by_sha: dict[str, int] = {}
    article_count = 0
    si_counts: dict[int, int] = {}
    aliases: dict[str, dict[str, Any]] = {}

    # Pass 1: assign 文献N to main articles
    for src in sources:
        sid = str(src.get("id") or "")
        ident = src.get("identity") or src.get("source") or {}
        role = ident.get("document_role") or "ARTICLE"
        if role == "ARTICLE":
            article_count += 1
            if ident.get("pdf_sha256"):
                article_index_by_sha[str(ident["pdf_sha256"])] = article_count
            alias = f"文献{article_count}"
            aliases[sid] = {
                "alias": alias,
                "source_id": sid,
                "title": scientific_filename_text(ident.get("title") or sid),
                "role": role,
                "document": src,
            }

    # Pass 2: assign 文献N的SIk to supplements/other roles
    orphan_si = 0
    for src in sources:
        sid = str(src.get("id") or "")
        if sid in aliases:
            continue
        ident = src.get("identity") or src.get("source") or {}
        parent_sha = str((ident.get("parent") or {}).get("pdf_sha256") or "")
        p_idx = article_index_by_sha.get(parent_sha)
        if p_idx is not None:
            si_counts[p_idx] = si_counts.get(p_idx, 0) + 1
            alias = f"文献{p_idx}的SI{si_counts[p_idx]}"
        else:
            orphan_si += 1
            alias = f"附件{orphan_si}"
        aliases[sid] = {
            "alias": alias,
            "source_id": sid,
            "title": scientific_filename_text(ident.get("title") or sid),
            "role": ident.get("document_role") or "SUPPLEMENT",
            "document": src,
        }
    return aliases


def format_citations_summary(
    citations: list[dict[str, Any]] | None, aliases: dict[str, dict[str, Any]]
) -> str:
    if not citations:
        return "无引用定位"
    parts = []
    for c in citations:
        sid = str(c.get("source_id") or "")
        alias = (aliases.get(sid) or {}).get("alias") or sid[:10]
        if is_tabular_citation(c):
            parts.append(f"{alias} SI · {tabular_coord_label(c)}")
        else:
            page = c.get("page")
            parts.append(f"{alias} 第{page}页" if page else alias)
    return "；".join(parts)


class ResultsPresenter:
    """Loads immutable results, validates citation locators, and manages export/revisions."""

    def __init__(self, ctx):
        self.ctx = ctx

    def list_results(self) -> list[dict[str, Any]]:
        rows = self.ctx.research.results()
        return [{**r, "display_label": result_version_label(r)} for r in rows]

    def load_result(self, path: str) -> dict[str, Any]:
        raw = self.ctx.research.read_result(path)
        aliases = build_source_aliases(raw)
        resp = raw.get("response") or {}
        validation = raw.get("validation") or {}
        return {
            "path": path,
            "raw": raw,
            "artifact_id": raw.get("artifact_id") or "",
            "aliases": aliases,
            "records": list(resp.get("records") or []),
            "claims": list(resp.get("claims") or []),
            "issues": list(resp.get("issues") or []),
            "requests": list(resp.get("requests") or []),
            "history_rows": revision_history_rows(raw),
            "source_count": len(aliases),
            "validated_citations": list(validation.get("citations") or []),
            "scientific_support": str(
                validation.get("scientific_support") or "not-verified"
            ),
        }

    def verify_citation_locator(
        self,
        result_path: str,
        source_id: str,
        *,
        citation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if citation is not None:
            return self.ctx.research.citation_document(
                result_path, source_id, citation=citation
            )
        return self.ctx.research.citation_document(result_path, source_id)

    def create_supplement_task(
        self, result_path: str, request_index: int
    ) -> dict[str, Any]:
        return self.ctx.research.supplement_task(result_path, int(request_index))

    def material_paper_ids(self, result_path: str) -> list[str]:
        mapping = self.ctx.research.result_material_papers(result_path) or {}
        return list(dict.fromkeys(str(pid) for pid in mapping.values() if pid))

    def export_bundle(
        self,
        result_path: str,
        *,
        name: str = "research-export",
        formats: list[str] | None = None,
    ) -> dict[str, Any]:
        return self.ctx.research.export([result_path], name=name, formats=formats)
